import datetime
import glob
import json
import logging
import math
import os
import pathlib
import re
import tempfile
import threading
import time
from abc import ABC, abstractmethod

import requests

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_SCRIPT_DIR))
# Weather responses are a purely derived cache (WEATHER_TTL, default 15 min, then
# re-fetched on demand), so they belong on tmpfs rather than the SD-backed
# project root. Writing them under _PROJECT_ROOT cost ~8,760 SD writes/yr when
# weather is enabled — the largest recurring app-layer flash writer (litclock-dev#434).
# /run/litclock is the pi-owned tmpfs dir created every boot by
# systemd/tmpfiles.d/litclock.conf (same dir as the heartbeat + status files);
# it's cleared on reboot, which is fine — a cold cache just triggers one fetch
# on the next tick. Overridable for tests + non-Pi hosts.
_CACHE_DIR = os.environ.get("LITCLOCK_WEATHER_CACHE_DIR", "/run/litclock")
# Sweeping the legacy SD-backed project root for stale caches is a one-time
# litclock-dev#434 migration, not a steady-state concern — record the (root, prefix) pairs
# already swept in this process so subsequent hourly fetches don't keep
# readdir-ing the flash-backed repo root for the life of the install. Reset on
# reboot (fresh process), which re-sweeps once — cheap.
_legacy_roots_swept: set = set()
# Units are interpolated into the cache filename; anything outside this
# pattern is a path-traversal vector. config.SETTINGS_ALLOWLIST also validates
# at write-ingress via atomic_update; this is defense-in-depth.
_UNITS_ALLOWED = re.compile(r"^[a-z]+$")
# Lat/lon are also interpolated into the cache filename (so a coord change
# from the M3 Settings tab gets a fresh cache miss instead of serving the
# old location's cached payload until WEATHER_TTL expires). Anything
# outside this pattern is a path-traversal vector. config.atomic_update
# already validates the env-side coord; this is the last guard before the
# filesystem write.
_COORD_ALLOWED = re.compile(r"^-?\d+(\.\d+)?$")


# litclock-dev#992 — the fetch sits in front of the minute's paint, so its cost
# is paid by the frame. Steady state is ~0.55s on a Zero 2 W (bench,
# 2026-12-06), but WEATHER_API_TIMEOUT defaults to 15s per phase and DNS is not
# covered by it at all, so a slow or dead API could hold a frame for 15s+ and
# then blank the weather. Three bounds, all of which matter more once
# WEATHER_TTL drops from 3600 to 900 and the fetch happens four times as often:
#
# FETCH_BUDGET_S — a hard wall-clock deadline on the whole fetch, DNS included.
#   The request runs on a daemon thread; past the deadline the paint carries on
#   without it. The thread keeps going for the rest of the paint (several
#   seconds) and, if it succeeds late, saves the response itself — so a clock
#   on a slow link still gets fresh weather a minute later rather than none.
#   os._exit at the end of the paint takes the thread with it either way.
#   WEATHER_FETCH_BUDGET_S overrides it, capped at MAX_FETCH_BUDGET_S: the
#   fetch runs before the render target is computed, so a long budget could
#   push the frame into the next minute.
# RETRY_BACKOFF_S — after a failure, do not try again for this long. Without it
#   a dead API costs every minute's frame the full budget.
# MAX_STALE_S — on a failure, keep painting the last good response up to this
#   old rather than dropping the weather. The renderer decides separately
#   whether each field is still fit to show (see literary_clock).
FETCH_BUDGET_S = 3.0
MAX_FETCH_BUDGET_S = 10.0
RETRY_BACKOFF_S = 300.0
MAX_STALE_S = 3 * 60 * 60
# Staging files _write_cache leaves behind when os._exit lands mid-write (the
# late-save path above). Swept once they are older than this.
_TMP_LITTER_AGE_S = 120

# OpenWeatherMap puts its API key in the URL (`appid=`), and requests quotes
# the URL in HTTPError / ConnectionError messages, which reach the journal.
_APPID_RE = re.compile(r"(appid=)[^&\s'\"]+", re.IGNORECASE)


def _redact(text):
    return _APPID_RE.sub(r"\1<redacted>", str(text))


class WeatherFetchError(Exception):
    """A failed or unusable weather fetch, with any API key already removed
    from its message (litclock-dev#992)."""


# The painter's TEMP_BAND (literary_clock): any temperature outside it is not
# painted, so a reply carrying only such values is not worth caching. Unit-
# agnostic by construction. Held equal to TEMP_BAND by tests/test_current_temp.py.
PAINTABLE_BAND = (-99, 199)


def _is_number(value):
    """A real number the painter would draw: not a bool (JSON true is an int to
    Python), not a string, finite, and inside PAINTABLE_BAND. A JSON integer
    past float range is rejected, not raised (litclock-dev#992 review)."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        number = float(value)
    except OverflowError:
        return False
    return math.isfinite(number) and PAINTABLE_BAND[0] <= number <= PAINTABLE_BAND[1]


def _is_range(high, low):
    """Today's high and low as the painter would draw them: both paintable, and
    the high not below the low."""
    return _is_number(high) and _is_number(low) and float(high) >= float(low)


def _env_seconds(name, default, allow_zero=False):
    """A positive, finite float from the environment, or ``default``. An empty
    value is env.sh.sample's own unset idiom, so it falls back silently.
    ``allow_zero`` keeps 0 meaning what it always has for WEATHER_TTL: fetch
    on every paint (litclock-dev#992 review)."""
    raw = os.getenv(name, "")
    if not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError:
        logging.warning(f"{name}={raw!r} is not a number; using {default}")
        return default
    if not ((value > 0 or (allow_zero and value == 0)) and math.isfinite(value)):
        logging.warning(f"{name}={raw!r} is out of range; using {default}")
        return default
    return value


def _fetch_budget():
    """The paint's wait for the fetch, in seconds: WEATHER_FETCH_BUDGET_S,
    capped at MAX_FETCH_BUDGET_S."""
    return min(_env_seconds("WEATHER_FETCH_BUDGET_S", FETCH_BUDGET_S), MAX_FETCH_BUDGET_S)


def _read_cache(cache_file_name):
    """The cached payload and its mtime, both from ONE open file: a late save
    can replace the path between a separate stat and open, pairing new bytes
    with the old file's age (litclock-dev#992 review)."""
    with open(cache_file_name) as file:
        mtime = os.fstat(file.fileno()).st_mtime
        return json.loads(file.read()), mtime


def _is_stale(filepath, ttl):
    """Return True if `filepath` is older than `ttl` seconds or doesn't exist.
    A file dated in the future (a backward clock step) counts as stale, so a
    bad mtime can never pin a cache or a back-off in place."""
    verdict = True
    if os.path.isfile(filepath):
        age = time.time() - os.path.getmtime(filepath)
        verdict = age > ttl or age < -60
    logging.debug("_is_stale(%s) - %s", filepath, verdict)
    return verdict


class BaseWeatherProvider(ABC):
    # _env_seconds, not float(): an empty `export WEATHER_TTL=` used to raise
    # here at import, which killed every minute's paint (litclock-dev#992).
    ttl = _env_seconds("WEATHER_TTL", 15 * 60, allow_zero=True)
    # When the payload get_response_data last returned was fetched (epoch
    # seconds): the cache file's mtime, or now for a live fetch. Providers
    # pass it through as ``fetchedAt`` so the renderer can judge each field's
    # freshness (litclock-dev#992). ``served_stale`` is True only when the
    # payload is the last good response handed back after a failed or skipped
    # fetch — the only case the renderer's age limits apply to.
    fetched_at = None
    served_stale = False

    # Filename stem used to derive this provider's cache file. Subclasses
    # override to distinguish provider responses (e.g. Open-Meteo and
    # OpenWeatherMap have different schemas and must never share a cache).
    # The active `units` value is appended so WEATHER_UNITS changes write to
    # a fresh file and never serve wrong-unit values under a new-unit label
    # (bug caught during issue litclock-dev#175 QA, 2026-04-11: the cache layer was
    # units-agnostic and a celsius-populated cache was being read back and
    # displayed with a °F label after the user changed units).
    _cache_prefix = "weather-cache"
    # Pre-refactor cache filenames this provider used. Listed explicitly so
    # the orphan sweep can also clean up legacy files whose names don't fit
    # the new `{prefix}-{units}.json` pattern (e.g. OpenWeatherMap used to
    # write to plain `weather-cache.json` before the prefix changed).
    _legacy_cache_filenames = ()

    @abstractmethod
    def get_weather(self):
        """
        Implement this method.
        Return a dictionary in this format:
        {"temperatureMin": "2.0", "temperatureMax": "15.1", "icon": "mostly_cloudy", ...}
        """
        pass

    def _payload_usable(self, payload):
        """Whether a parsed response carries anything the clock can paint.
        Checked BEFORE the response replaces the cache, so an error body that
        is valid JSON (``{}``) never overwrites the last good one."""
        return isinstance(payload, dict)

    def c_to_f(self, celsius):
        """
        Return the Fahrenheit value from a given Celsius
        """
        return (float(celsius) * 9 / 5) + 32

    def is_daytime(self, location_lat, location_long):
        """Return whether it's daytime at the given lat/long RIGHT NOW.

        History of this function's bugs (you're welcome, future us):

        1. The original code did `LocationInfo(location_lat, location_long)`.
           `astral.LocationInfo.__init__` signature is
           `(name='Greenwich', region='England', timezone='Europe/London',
             latitude=51.4733, longitude=-0.0008328)`, so the positional args
           landed as `name` and `region`, and the observer silently defaulted
           to Greenwich. Every is_daytime check for the last N months was
           asking "is it currently daytime in *London*?" regardless of where
           the user actually was. That's why the LitClock in Austin TX shows
           a day icon at 1 AM local.

        2. The obvious fix ("use kwargs") has a subtler bug: astral's
           `sun(observer, date=dt)` takes `dt.date()` — a UTC date — and
           returns the sunrise/sunset that occur during that UTC day at the
           observer. For a location far from Greenwich, "the sunset during
           UTC April 11" can be the PREVIOUS local day's sunset. Comparing
           `sunrise <= dt <= sunset` then fails in the middle of the local
           daytime because `sunset` is from yesterday local. Tested: at 12 PM
           CDT noon in Austin, the kwargs fix still returns is_day=False.

        We avoid both bugs by using `astral.sun.elevation(observer, dt)` —
        the sun's angular elevation above the horizon at the exact moment
        in question. Positive elevation = sun is up = daytime. No date
        arithmetic, no sunrise/sunset edge cases, no timezone guesswork.

        astral is imported lazily so the weather test suite can still run
        in CI environments where astral isn't installed — only this one
        function needs it, and everything else in the module (including
        the unit-aware cache tests) works without it.
        """
        from astral import Observer
        from astral.sun import elevation

        observer = Observer(latitude=float(location_lat), longitude=float(location_long))
        now_utc = datetime.datetime.now(datetime.UTC)
        sun_elevation = elevation(observer, now_utc)
        is_day = sun_elevation > 0
        logging.debug(f"is_daytime({location_lat}, {location_long}) elev={sun_elevation:.1f}° → {is_day}")
        return is_day

    def _cache_file_path(self):
        """Return the unit + location-aware cache file path for this provider.

        Filename shape: ``{prefix}-{units}-{lat}-{lon}.json``. Including
        coordinates in the cache key means changing location from the
        Control PWA Settings tab (M3) gets a cache miss on the very next
        tick instead of serving the old location's payload until
        WEATHER_TTL expires (caught during M3 hardware QA: user moved
        from Austin TX to Dublin CA, lat/lon updated in env.sh, but
        the e-ink kept rendering Austin's temperature for an hour).

        Defense-in-depth: assert units AND coords match the allowlist
        before interpolating into a filesystem path. The setup form +
        ``config.atomic_update`` validate at ingress, but a future bug
        could bypass that, and this is the last line before ``open(w)``.

        Empty/None coords (location unconfigured) bypass the path entirely
        — callers gate on `location_lat and location_long` upstream and
        don't reach the cache path in that case. We still produce a
        deterministic filename if invoked, so subclasses that override
        ``get_weather`` can rely on it.
        """
        if not _UNITS_ALLOWED.match(self.units):
            raise ValueError(f"Invalid WEATHER_UNITS {self.units!r} — refusing to build cache path")
        lat = str(self.location_lat or "")
        lon = str(self.location_long or "")
        if not _COORD_ALLOWED.match(lat) or not _COORD_ALLOWED.match(lon):
            raise ValueError(f"Invalid coordinates lat={lat!r} lon={lon!r} — refusing to build cache path")
        return os.path.join(_CACHE_DIR, f"{self._cache_prefix}-{self.units}-{lat}-{lon}.json")

    def _sweep_orphan_caches(self, active=None):
        """Remove cache files left over from a prior `units`/location config or
        from the pre-refactor unit-less filename. Runs at the start of every
        cache read/write — it's cheap (a glob), a no-op when there are no
        orphans, and only writes logs when it actually deletes something. This
        is the defense-in-depth layer behind `_cache_file_path`: even if
        something still looks up the legacy filename, the orphan gets swept
        before it can be read.

        Always sweeps the active tmpfs cache dir (`_CACHE_DIR`) — units/coords
        can change on any tick. The legacy SD-backed project root
        (`_PROJECT_ROOT`) is swept only ONCE per process (via
        `_legacy_roots_swept`): litclock-dev#434 moved the cache onto tmpfs, so scanning
        the old root is a one-time migration that drops any stale flash-
        resident file on the first fetch — no need to readdir the SD card on
        every hourly fetch thereafter.

        `active` is the current cache path; pass it in to avoid recomputing it
        (the caller already has it), falling back to computing it if omitted.
        """
        if active is None:
            active = self._cache_file_path()
        roots = [_CACHE_DIR]
        legacy_key = (_PROJECT_ROOT, self._cache_prefix)
        if legacy_key not in _legacy_roots_swept:
            _legacy_roots_swept.add(legacy_key)
            roots.append(_PROJECT_ROOT)
        candidates = set()
        # dict.fromkeys dedups when _CACHE_DIR == _PROJECT_ROOT (dev/override
        # hosts pointing both at one dir) so we don't glob the same dir twice.
        for base in dict.fromkeys(roots):
            # Files matching "weather-cache-openmeteo-*.json" etc. (prior units)
            candidates.update(glob.glob(os.path.join(base, f"{self._cache_prefix}-*.json")))
            # Pre-refactor unit-less filename derived from the current prefix
            # (e.g. "weather-cache-openmeteo.json" for Open-Meteo)
            legacy = os.path.join(base, f"{self._cache_prefix}.json")
            if os.path.exists(legacy):
                candidates.add(legacy)
            # Additional subclass-declared legacy filenames (e.g. OpenWeatherMap
            # used to write to plain "weather-cache.json")
            for name in self._legacy_cache_filenames:
                p = os.path.join(base, name)
                if os.path.exists(p):
                    candidates.add(p)
            # Back-off markers for a previous units/location (litclock-dev#992).
            candidates.update(glob.glob(os.path.join(base, f"{self._cache_prefix}-*.json.failed")))
        candidates.discard(active + ".failed")
        for tmp in glob.glob(os.path.join(_CACHE_DIR, ".weather-cache.tmp.*")):
            try:
                if time.time() - os.path.getmtime(tmp) > _TMP_LITTER_AGE_S:
                    os.unlink(tmp)
            except OSError:
                pass
        for f in candidates:
            if f == active:
                continue
            try:
                os.unlink(f)
                logging.info(f"Removed orphan weather cache: {os.path.basename(f)}")
            except OSError as e:
                logging.debug(f"Could not remove orphan cache {f}: {e}")

    def _write_cache(self, cache_file_name, payload, mtime=None):
        """Persist a fetched response to the cache, best-effort + atomic.

        Best-effort: the tmpfs cache dir (litclock-dev#434) is normally present (created at
        boot by systemd/tmpfiles.d and kept warm by the heartbeat writer), but
        if it's missing/unwritable we log and return rather than propagate —
        the caller already holds the live data and must still render.

        Atomic: write to a temp file in the same dir then ``os.replace`` so a
        process crash mid-write can't leave a truncated JSON that the next
        cache-hit read would choke on (matching ``literary_clock``'s
        ``_write_status_file`` and ``collected_marker._atomic_write``).

        ``mtime`` dates the staging file BEFORE the replace, so the date and the
        content land together: a kill between them cannot leave new bytes with
        the wrong age. Returns True only when the cache was replaced, so a
        failed save never re-dates the old file (litclock-dev#992 port review).
        """
        cache_dir = os.path.dirname(cache_file_name)
        tmp_path = None
        try:
            if cache_dir:
                os.makedirs(cache_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(dir=cache_dir or None, prefix=".weather-cache.tmp.")
            with os.fdopen(fd, "w") as text_file:
                json.dump(payload, text_file, indent=4)
            if mtime is not None:
                os.utime(tmp_path, (mtime, mtime))
            os.replace(tmp_path, cache_file_name)
            tmp_path = None
            return True
        except OSError as e:
            logging.warning(f"Weather cache write skipped ({cache_file_name}): {e}")
            return False
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def get_response_data(self, url, headers=None, cache_file_name=None):
        """
        Perform an HTTP GET for a `url` with optional `headers`.
        Caches the response in `cache_file_name` for WEATHER_TTL seconds.
        If `cache_file_name` is None, uses the provider's unit-aware cache
        file. Returns the response as JSON.
        """
        if headers is None:
            headers = {}
        if cache_file_name is None:
            cache_file_name = self._cache_file_path()
            self._sweep_orphan_caches(active=cache_file_name)

        if not _is_stale(cache_file_name, self.ttl) and not self._from_earlier_day(cache_file_name):
            logging.info("Found in cache.")
            payload, self.fetched_at = _read_cache(cache_file_name)
            self.served_stale = False
            return payload

        # The back-off protects frames from paying the budget every minute
        # while a last good response is there to paint instead. With nothing
        # to serve (first paint after boot, a new location, a reset) there is
        # nothing to protect: retry on the next paint (litclock-dev#992 review).
        failed_marker = cache_file_name + ".failed"
        if not self._has_fallback(cache_file_name) or _is_stale(failed_marker, RETRY_BACKOFF_S):
            logging.info("Cache file is stale. Fetching from source.")
            try:
                response_json = self._fetch_within_budget(url, headers, cache_file_name, failed_marker)
            except ImportError:
                raise  # a broken dependency is not a weather outage
            except Exception as error:
                logging.error(f"Request failed: {_redact(error)}")
                self._mark_failed(failed_marker)
                return self._stale_or_raise(cache_file_name, error)
            self.fetched_at = time.time()
            self.served_stale = False
            return response_json

        logging.info("Weather fetch failed recently; not retrying yet.")
        return self._stale_or_raise(cache_file_name, WeatherFetchError("weather fetch in back-off after a failure"))

    @staticmethod
    def _has_fallback(cache_file_name):
        """Whether _stale_or_raise would have a last good response to paint."""
        try:
            age = time.time() - os.path.getmtime(cache_file_name)
        except OSError:
            return False
        return 0 <= age <= MAX_STALE_S

    @staticmethod
    def _from_earlier_day(cache_file_name):
        """A cache written on an earlier local day holds yesterday's high and
        low, so it is refetched at midnight however fresh it is by TTL."""
        try:
            written = datetime.datetime.fromtimestamp(os.path.getmtime(cache_file_name)).date()
        except OSError:
            return False
        return written < datetime.datetime.now().date()

    def _fetch_within_budget(self, url, headers, cache_file_name, failed_marker):
        """GET ``url``, parse it, and save it, giving up waiting after the budget
        of wall-clock time however the time is spent (DNS, connect, a trickling
        body). The save happens on the worker thread, so a response that lands
        after the paint stopped waiting is still kept. litclock-dev#992."""
        budget = _fetch_budget()
        # NOT capped at the budget: the paint stops waiting at the budget, but
        # the worker keeps going for the rest of the paint, and a server that
        # takes 4s to answer must still be able to land a late save (litclock-dev#992
        # review). os._exit at the end of the paint bounds it either way.
        timeout = _env_seconds("WEATHER_API_TIMEOUT", 15.0)
        result = {}
        started = time.time()

        def run():
            try:
                response = requests.get(url, headers=headers, timeout=timeout)
                response.raise_for_status()
                payload = json.loads(response.text)
                if not self._payload_usable(payload):
                    raise WeatherFetchError("weather response carried nothing usable")
            except ImportError as error:
                result["error"] = error
                return
            except Exception as error:  # handed to the caller, key removed
                result["error"] = WeatherFetchError(_redact(f"{type(error).__name__}: {error}"))
                return
            # Best-effort and after the fetch, so a cache-write failure can never
            # sink the render — the caller already holds the data (litclock-dev#434 review).
            # Dated by when the request STARTED: a response asked for at
            # 23:59:56 and saved after midnight holds yesterday's range, and must
            # read as yesterday's (litclock-dev#992 review). A failed save leaves the old
            # cache and the back-off marker exactly as they were (litclock-dev#992 port review).
            if self._write_cache(cache_file_name, payload, mtime=started):
                try:
                    os.unlink(failed_marker)
                except OSError:
                    pass
            result["json"] = payload

        worker = threading.Thread(target=run, name="weather-fetch", daemon=True)
        worker.start()
        worker.join(budget)
        if worker.is_alive():
            raise WeatherFetchError(f"weather fetch exceeded its {budget:g}s budget")
        if "error" in result:
            raise result["error"]
        return result["json"]

    def _mark_failed(self, failed_marker):
        """Record a failed fetch so the next minutes do not each pay the budget
        again. Best-effort: losing the marker costs one more attempt, no more."""
        try:
            pathlib.Path(failed_marker).touch()
        except OSError as e:
            logging.debug(f"Could not record the weather fetch failure ({failed_marker}): {e}")

    def _stale_or_raise(self, cache_file_name, error):
        """After a failed or skipped fetch, the last good response if it is no
        older than MAX_STALE_S; otherwise re-raise, and the frame goes out
        without weather as it always has. The renderer decides which of its
        fields are still fit to paint (``served_stale``)."""
        try:
            payload, mtime = _read_cache(cache_file_name)
            age = time.time() - mtime
            if 0 <= age <= MAX_STALE_S:
                self.fetched_at = mtime
                self.served_stale = True
                logging.warning(
                    f"Weather fetch unavailable ({_redact(error)}); using the last response, {age / 60:.0f} min old"
                )
                return payload
        except (OSError, ValueError):
            pass
        raise error
