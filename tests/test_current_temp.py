"""litclock-dev#992 — the current temperature in the masthead, and the fetch
bounds that make a 900s weather refresh safe to ship.

Four groups:
  * the provider fetch: a hard wall-clock budget, a back-off after a failure,
    the last good response served on a failure instead of no weather, a late
    response still saved, an unusable body never overwriting a good cache;
  * the providers: each part of a reply read on its own, and OpenWeatherMap
    painting the current reading alone (owner decision 2026-12-06);
  * the renderer: which fields are fit to paint, and that the bar layout fits
    the weather cell for every value the strip can be handed;
  * update.sh: an unedited WEATHER_TTL=3600 moves to 900 once per clock, and
    nothing else does.

The painter's own wiring (main() -> the masthead) is tested beside the other
main() weather tests, in tests/test_literary_clock.py::TestMainWeatherHardening.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))
UPDATE_SH = REPO_ROOT / "scripts" / "update.sh"

for _mod in ("astral", "astral.sun"):
    sys.modules.setdefault(_mod, MagicMock())

from weather_providers import base_provider  # noqa: E402
from weather_providers.open_meteo import OpenMeteo  # noqa: E402
from weather_providers.openweathermap import OpenWeatherMap  # noqa: E402

FetchError = base_provider.WeatherFetchError
_REAL_FROM_EARLIER_DAY = staticmethod(base_provider.BaseWeatherProvider._from_earlier_day)

PAYLOAD = {
    "current": {"temperature_2m": 45.0, "weather_code": 2},
    "daily": {"time": ["2026-12-04"], "temperature_2m_max": [47.0], "temperature_2m_min": [39.0]},
}


class _Resp:
    def __init__(self, body):
        self.text = json.dumps(body)

    def raise_for_status(self):
        pass


def _boom(*a, **k):
    raise ConnectionError("api down")


def _no_request(*a, **k):
    pytest.fail("a request was made")


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.setattr(base_provider, "_CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(base_provider, "_PROJECT_ROOT", str(tmp_path))
    for name in ("WEATHER_FETCH_BUDGET_S", "WEATHER_API_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    # Real mtimes: a test run just after midnight would see its own
    # minutes-old cache as yesterday's. The day rule has its own test.
    monkeypatch.setattr(base_provider.BaseWeatherProvider, "_from_earlier_day", staticmethod(lambda _p: False))
    p = OpenMeteo("40", "-90", "imperial")
    p.ttl = 900
    monkeypatch.setattr(p, "is_daytime", lambda *a: True)
    return p


def _age(path, seconds):
    t = time.time() - seconds
    os.utime(path, (t, t))


def _cache(provider, seconds_old, body=PAYLOAD):
    cache = Path(provider._cache_file_path())
    cache.write_text(json.dumps(body))
    _age(cache, seconds_old)
    return cache


def _marker(provider, seconds_old=0):
    marker = Path(provider._cache_file_path() + ".failed")
    marker.write_text("")
    _age(marker, seconds_old)
    return marker


# ── the provider fetch ───────────────────────────────────────────────────


class TestProviderFetch:
    def test_live_fetch_returns_current_temp_and_fetch_time(self, provider, monkeypatch):
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(PAYLOAD))
        before = time.time()
        w = provider.get_weather()
        assert w["temperatureNow"] == 45.0
        assert w["temperatureMax"] == 47.0 and w["temperatureMin"] == 39.0
        assert before <= w["fetchedAt"] <= time.time()
        assert w["stale"] is False

    def test_cached_fetch_reports_the_cache_time_not_now(self, provider, monkeypatch):
        _cache(provider, 300)
        monkeypatch.setattr(base_provider.requests, "get", _no_request)
        w = provider.get_weather()
        assert w["fetchedAt"] == pytest.approx(time.time() - 300, abs=2)
        assert w["stale"] is False

    def test_a_hanging_fetch_is_cut_off_at_the_budget(self, provider, monkeypatch):
        """The whole point: a stuck API must not hold the minute's frame. The
        sleep stands in for anything requests' own timeout does not cover
        (DNS, a trickling body)."""
        monkeypatch.setenv("WEATHER_FETCH_BUDGET_S", "0.3")
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: time.sleep(5))
        t0 = time.monotonic()
        with pytest.raises(FetchError, match="budget"):
            provider.get_response_data("http://x")
        assert time.monotonic() - t0 < 2.0  # gstack-timing-ok: 0.3s budget vs a 5s hang; 2s is slack, not the claim

    def test_a_late_response_is_still_saved(self, provider, monkeypatch):
        """A clock on a slow link: the paint stops waiting at the budget, but a
        response that lands during the rest of the paint is kept, so the next
        minute has fresh weather instead of none (litclock-dev#992 review)."""
        monkeypatch.setenv("WEATHER_FETCH_BUDGET_S", "0.2")

        def slow(*a, **k):
            time.sleep(0.5)
            return _Resp(PAYLOAD)

        monkeypatch.setattr(base_provider.requests, "get", slow)
        asked = time.time()
        with pytest.raises(FetchError):
            provider.get_response_data("http://x")
        cache = Path(provider._cache_file_path())
        deadline = time.monotonic() + 5
        while not cache.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert json.loads(cache.read_text()) == PAYLOAD
        marker = Path(str(cache) + ".failed")
        while marker.exists() and time.monotonic() < deadline:  # unlinked just after the write
            time.sleep(0.05)
        # dated by when it was ASKED for: a 23:59:56 request saved after
        # midnight must still read as yesterday's
        assert cache.stat().st_mtime == pytest.approx(asked, abs=0.2)
        assert not Path(str(cache) + ".failed").exists()

    def test_a_failed_save_leaves_the_old_cache_and_marker_alone(self, provider, monkeypatch):
        """A full /run: the save fails, and the OLD cache must keep its own
        age. Re-dating it served stale weather as fresh, once per TTL, for as
        long as writes kept failing (litclock-dev#992 port review)."""
        old = {**PAYLOAD, "current": {"temperature_2m": 30.0, "weather_code": 2}}
        cache = _cache(provider, 2 * 3600, body=old)
        old_mtime = cache.stat().st_mtime
        marker = _marker(provider, 600)
        marker_mtime = marker.stat().st_mtime

        def full(*a, **k):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(base_provider.tempfile, "mkstemp", full)
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(PAYLOAD))
        w = provider.get_weather()
        assert (w["temperatureNow"], w["stale"]) == (45.0, False), "the live reply, not the old cache"
        assert cache.stat().st_mtime == pytest.approx(old_mtime, abs=0.01)
        assert json.loads(cache.read_text()) == old
        assert marker.exists(), "nothing was saved, so the back-off stands"
        assert marker.stat().st_mtime == pytest.approx(marker_mtime, abs=0.01)

    def test_the_worker_keeps_the_api_timeout_not_the_budget(self, provider, monkeypatch):
        """Capping the request timeout at the 3s budget made a server that
        takes 4s to answer fail every time, so the late save never landed."""
        seen = {}

        def get(url, headers=None, timeout=None):
            seen["timeout"] = timeout
            return _Resp(PAYLOAD)

        monkeypatch.setattr(base_provider.requests, "get", get)
        provider.get_response_data("http://x")
        assert seen["timeout"] == 15.0
        assert base_provider._fetch_budget() == base_provider.FETCH_BUDGET_S

    def test_the_budget_override_is_capped(self, monkeypatch):
        """The fetch runs before the render target is computed, so a huge
        budget could push the frame into the next minute."""
        monkeypatch.setenv("WEATHER_FETCH_BUDGET_S", "100")
        assert base_provider._fetch_budget() == base_provider.MAX_FETCH_BUDGET_S
        monkeypatch.setenv("WEATHER_FETCH_BUDGET_S", "1.5")
        assert base_provider._fetch_budget() == 1.5

    def test_a_failure_serves_the_last_good_response_marked_stale(self, provider, monkeypatch):
        _cache(provider, 2 * 3600)  # stale by TTL, inside MAX_STALE_S
        monkeypatch.setattr(base_provider.requests, "get", _boom)
        w = provider.get_weather()
        assert w["temperatureMax"] == 47.0
        assert w["fetchedAt"] == pytest.approx(time.time() - 2 * 3600, abs=2)
        assert w["stale"] is True

    def test_a_failure_with_only_a_too_old_response_raises(self, provider, monkeypatch):
        _cache(provider, base_provider.MAX_STALE_S + 60)
        monkeypatch.setattr(base_provider.requests, "get", _boom)
        with pytest.raises(FetchError):
            provider.get_weather()

    @pytest.mark.parametrize(
        "body",
        [
            {},
            {"current": {"temperature_2m": False}},
            {"current": {"temperature_2m": "N/A"}},
            {"current": {"temperature_2m": 999}},
            {"daily": {"temperature_2m_max": [39], "temperature_2m_min": [47]}},
        ],
        ids=["empty", "bool", "string", "out-of-band", "inverted-range"],
    )
    def test_an_unusable_body_never_overwrites_the_good_cache(self, provider, monkeypatch, body):
        """A 200 carrying `{}` (or a temperature that is not a number) used to
        replace the last good response and blank the weather for a whole TTL
        (litclock-dev#992 review)."""
        cache = _cache(provider, 2 * 3600)
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(body))
        w = provider.get_weather()
        assert w["temperatureNow"] == 45.0 and w["stale"] is True
        assert json.loads(cache.read_text()) == PAYLOAD
        assert Path(str(cache) + ".failed").exists()

    def test_after_a_failure_the_next_minutes_do_not_retry(self, provider, monkeypatch):
        """A dead API must cost one frame the budget, not every frame, while
        there is a last good response to paint instead."""
        _cache(provider, 3600)
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise ConnectionError("api down")

        monkeypatch.setattr(base_provider.requests, "get", boom)
        for _ in range(3):
            assert provider.get_response_data("http://x") == PAYLOAD
        assert len(calls) == 1

    def test_a_too_old_fallback_does_not_hold_the_back_off(self, provider, monkeypatch):
        """After a long outage the cache is past MAX_STALE_S: nothing to serve,
        so the minute connectivity returns must fetch."""
        _cache(provider, base_provider.MAX_STALE_S + 60)
        _marker(provider)
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(PAYLOAD))
        assert provider.get_weather()["stale"] is False

    def test_an_overflowing_current_reading_does_not_cost_the_range(self, provider, monkeypatch):
        body = {"current": {"temperature_2m": 10**400}, "daily": PAYLOAD["daily"]}
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(body))
        assert provider.get_weather()["temperatureMax"] == 47.0

    def test_the_provider_band_is_the_painters_band(self):
        lc = pytest.importorskip("literary_clock")
        assert base_provider.PAINTABLE_BAND == lc.TEMP_BAND

    def test_with_nothing_to_serve_the_next_minute_retries(self, provider, monkeypatch):
        """First paint after boot, a new location, a reset: no cache. Pausing
        five minutes would only leave the strip blank (litclock-dev#992 review)."""
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise ConnectionError("no network yet")

        monkeypatch.setattr(base_provider.requests, "get", boom)
        for _ in range(3):
            with pytest.raises(FetchError):
                provider.get_response_data("http://x")
        assert len(calls) == 3

    def test_in_back_off_the_last_good_response_is_served_without_a_request(self, provider, monkeypatch):
        _cache(provider, 3600)
        _marker(provider)
        monkeypatch.setattr(base_provider.requests, "get", _no_request)
        w = provider.get_weather()
        assert w["fetchedAt"] == pytest.approx(time.time() - 3600, abs=2)
        assert w["stale"] is True

    def test_a_fresh_cache_wins_over_a_fresh_marker(self, provider, monkeypatch):
        _cache(provider, 60)
        _marker(provider)
        monkeypatch.setattr(base_provider.requests, "get", _no_request)
        assert provider.get_weather()["stale"] is False

    def test_a_stale_cache_is_replaced_by_a_successful_fetch(self, provider, monkeypatch):
        cache = _cache(provider, 3600, body={"current": {"temperature_2m": 1.0}})
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(PAYLOAD))
        w = provider.get_weather()
        assert w["temperatureNow"] == 45.0 and w["stale"] is False
        assert w["fetchedAt"] == pytest.approx(time.time(), abs=2)
        assert time.time() - cache.stat().st_mtime < 5

    def test_the_back_off_expires(self, provider, monkeypatch):
        _cache(provider, 3600, body={"current": {"temperature_2m": 1.0}})
        monkeypatch.setattr(base_provider.requests, "get", _boom)
        assert provider.get_weather()["stale"] is True
        _age(provider._cache_file_path() + ".failed", base_provider.RETRY_BACKOFF_S + 1)
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(PAYLOAD))
        w = provider.get_weather()
        assert w["temperatureNow"] == 45.0 and w["stale"] is False

    def test_a_future_dated_marker_does_not_pin_the_back_off(self, provider, monkeypatch):
        """A backward clock step leaves the marker in the future; it must not
        block retries until the clock catches up."""
        _cache(provider, 3600)
        marker = _marker(provider)
        _age(marker, -3600)
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(PAYLOAD))
        assert provider.get_response_data("http://x") == PAYLOAD

    def test_a_success_clears_the_back_off(self, provider, monkeypatch):
        marker = _marker(provider, base_provider.RETRY_BACKOFF_S + 1)
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(PAYLOAD))
        provider.get_response_data("http://x")
        assert not marker.exists()

    def test_a_cache_from_an_earlier_day_is_refetched_however_fresh(self, provider, monkeypatch):
        """Yesterday's response holds yesterday's high and low."""
        monkeypatch.setattr(base_provider.BaseWeatherProvider, "_from_earlier_day", _REAL_FROM_EARLIER_DAY)
        provider.ttl = 10**7
        _cache(provider, 26 * 3600)
        calls = []
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: calls.append(1) or _Resp(PAYLOAD))
        provider.get_weather()
        assert calls == [1]

    def test_the_api_key_never_reaches_the_log(self, tmp_path, monkeypatch, caplog):
        """requests quotes the URL in its errors, and OpenWeatherMap's URL
        carries the key as `appid=`."""
        monkeypatch.setattr(base_provider, "_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(base_provider, "_PROJECT_ROOT", str(tmp_path))
        p = OpenWeatherMap("SECRETKEY123", "40", "-90", "metric")

        def denied(url, **k):
            raise base_provider.requests.HTTPError(f"401 Client Error: Unauthorized for url: {url}")

        monkeypatch.setattr(base_provider.requests, "get", denied)
        caplog.set_level(logging.DEBUG)
        with pytest.raises(FetchError) as info:
            p.get_weather()
        assert "appid=" in str(info.value), "the control: the URL is in the message"
        assert "SECRETKEY123" not in str(info.value)
        assert "SECRETKEY123" not in caplog.text

    def test_the_sweep_removes_old_markers_and_staging_litter(self, provider):
        old = Path(provider._cache_file_path()).with_name("weather-cache-openmeteo-imperial-1-1.json.failed")
        old.write_text("")
        mine = _marker(provider)
        litter = Path(base_provider._CACHE_DIR) / ".weather-cache.tmp.abc123"
        litter.write_text("{")
        _age(litter, base_provider._TMP_LITTER_AGE_S + 1)
        young = Path(base_provider._CACHE_DIR) / ".weather-cache.tmp.def456"
        young.write_text("{")
        provider._sweep_orphan_caches()
        assert not old.exists() and not litter.exists()
        assert mine.exists() and young.exists(), "the active marker and an in-flight write survive"

    @pytest.mark.parametrize("raw", ["", "abc", "0", "-1", "nan", "inf"])
    def test_a_bad_budget_value_falls_back_to_the_default(self, monkeypatch, raw):
        monkeypatch.setenv("WEATHER_FETCH_BUDGET_S", raw)
        assert base_provider._env_seconds("WEATHER_FETCH_BUDGET_S", 3.0) == 3.0

    def test_an_empty_weather_ttl_does_not_crash_the_import(self):
        """`export WEATHER_TTL=` is env.sh.sample's unset idiom; a bare float()
        at class definition used to raise and kill every minute's paint."""
        r = subprocess.run(
            [sys.executable, "-c", "import weather_providers.base_provider as b; print(b.BaseWeatherProvider.ttl)"],
            cwd=REPO_ROOT / "src",
            env={**os.environ, "WEATHER_TTL": ""},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip() == "900"

    def test_a_zero_weather_ttl_still_means_fetch_every_paint(self):
        r = subprocess.run(
            [sys.executable, "-c", "import weather_providers.base_provider as b; print(b.BaseWeatherProvider.ttl)"],
            cwd=REPO_ROOT / "src",
            env={**os.environ, "WEATHER_TTL": "0"},
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert r.returncode == 0, r.stderr
        assert float(r.stdout.strip()) == 0


# ── the providers ────────────────────────────────────────────────────────


class TestProviderParts:
    def test_open_meteo_without_a_daily_block_keeps_the_current_reading(self, provider, monkeypatch):
        body = {"current": {"temperature_2m": 45.0, "weather_code": 2}}
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(body))
        w = provider.get_weather()
        assert w["temperatureNow"] == 45.0
        assert w["temperatureMax"] is None and w["temperatureMin"] is None
        assert w["icon"] == "cloud_sun"

    def test_open_meteo_with_empty_daily_arrays_keeps_the_current_reading(self, provider, monkeypatch):
        body = {"current": {"temperature_2m": 45.0, "weather_code": 2}, "daily": {"temperature_2m_max": []}}
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(body))
        assert provider.get_weather()["temperatureNow"] == 45.0

    def test_open_meteo_without_a_current_block_keeps_the_range(self, provider, monkeypatch):
        body = {"daily": PAYLOAD["daily"]}
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(body))
        w = provider.get_weather()
        assert w["temperatureNow"] is None and w["icon"] is None
        assert (w["temperatureMax"], w["temperatureMin"]) == (47.0, 39.0)

    def test_open_meteo_with_an_overflowing_weather_code_keeps_the_temperatures(self, provider, monkeypatch):
        body = {"current": {"temperature_2m": 45.0, "weather_code": float("inf")}, "daily": PAYLOAD["daily"]}
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(body))
        w = provider.get_weather()
        assert w["temperatureNow"] == 45.0 and w["icon"] is None

    def test_openweathermap_with_malformed_conditions_keeps_the_reading(self, tmp_path, monkeypatch):
        monkeypatch.setattr(base_provider, "_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(base_provider, "_PROJECT_ROOT", str(tmp_path))
        body = {"main": {"temp": 12}, "weather": ["clear"]}
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(body))
        p = OpenWeatherMap("k", "0", "0", "metric")
        monkeypatch.setattr(p, "is_daytime", lambda *a: True)
        w = p.get_weather()
        assert w["temperatureNow"] == 12 and w["icon"] is None

    def test_openweathermap_paints_the_current_reading_alone(self, tmp_path, monkeypatch):
        """Owner decision 2026-12-06: OWM's temp_min/temp_max are the spread at
        the observation time, not today's range, so no range is offered."""
        monkeypatch.setattr(base_provider, "_CACHE_DIR", str(tmp_path))
        monkeypatch.setattr(base_provider, "_PROJECT_ROOT", str(tmp_path))
        body = {
            "main": {"temp": 12.5, "temp_min": 10, "temp_max": 15},
            "weather": [{"id": 800, "description": "clear"}],
        }
        monkeypatch.setattr(base_provider.requests, "get", lambda *a, **k: _Resp(body))
        p = OpenWeatherMap("k", "0", "0", "metric")
        monkeypatch.setattr(p, "is_daytime", lambda *a: True)
        t0 = time.time()
        w = p.get_weather()
        assert w["temperatureNow"] == 12.5
        assert w["temperatureMax"] is None and w["temperatureMin"] is None
        assert t0 <= w["fetchedAt"] <= time.time()
        assert w["icon"]


# ── the renderer ─────────────────────────────────────────────────────────

lc = pytest.importorskip("literary_clock")
from PIL import Image, ImageDraw  # noqa: E402

NOON = datetime(2026, 12, 4, 12, 0)
NOON_S = NOON.timestamp()


def _w(**over):
    w = {"temperatureNow": 45, "temperatureMax": 47, "temperatureMin": 39, "fetchedAt": NOON_S - 60}
    w.update(over)
    return w


def _fields(w, degrees="°F", target=NOON, wall=NOON_S):
    return lc._weather_fields(w, degrees, target=target, wall_clock=wall)


class TestWeatherFields:
    def test_all_three_fresh_gives_the_bar_layout(self):
        f = _fields(_w())
        assert (f.now, f.high, f.low) == ("45°F", "47°", "39°")
        assert f.range_pos == pytest.approx(0.75)
        assert f.icon_ok

    def test_a_stale_old_current_reading_drops_to_the_two_line_layout(self):
        """Owner rule: current unavailable -> exactly today's layout, units on."""
        f = _fields(_w(stale=True, fetchedAt=NOON_S - lc.NOW_MAX_AGE_S - 1))
        assert (f.now, f.range_pos, f.high, f.low) == (None, None, "47°F", "39°F")
        assert not f.icon_ok, "the icon describes the same stale moment"

    def test_a_young_stale_reading_is_still_painted(self):
        """A failed fetch serves the last good reply marked stale. Inside
        NOW_MAX_AGE_S it keeps the full layout; dropping it here would flip
        the layout on every back-off minute after one blip."""
        f = _fields(_w(stale=True, fetchedAt=NOON_S - 6 * 60))
        assert (f.now, f.high, f.low) == ("45°F", "47°", "39°")
        assert f.icon_ok

    def test_a_normal_cache_hit_keeps_the_current_reading_however_old(self):
        """A clock left on WEATHER_TTL=3600: a 59-minute-old cache hit is the
        owner's chosen freshness, not a failure. The age limit here used to
        flip the layout for 15 minutes every hour (litclock-dev#992 review)."""
        f = _fields(_w(fetchedAt=NOON_S - 59 * 60))
        assert f.now == "45°F" and f.icon_ok

    def test_a_malformed_current_reading_drops_to_the_two_line_layout(self):
        f = _fields(_w(temperatureNow="N/A"))
        assert (f.now, f.high, f.low) == (None, "47°F", "39°F")

    def test_a_missing_current_reading_drops_to_the_two_line_layout(self):
        w = _w()
        del w["temperatureNow"]
        assert (_fields(w).now, _fields(w).high) == (None, "47°F")

    def test_the_painted_minute_decides_the_day_not_the_wall_clock(self):
        """The 23:59:56 run paints 00:00: yesterday's range must not sit beside
        tomorrow's date."""
        wall = datetime(2026, 12, 4, 23, 59, 56)
        f = _fields(_w(fetchedAt=wall.timestamp() - 600), target=datetime(2026, 12, 5, 0, 0), wall=wall.timestamp())
        assert (f.now, f.high, f.low) == ("45°F", None, None)

    def test_an_inverted_range_is_not_drawn(self):
        f = _fields(_w(temperatureMax=39, temperatureMin=47))
        assert (f.now, f.range_pos, f.high, f.low) == ("45°F", None, None, None)

    def test_no_fetch_time_counts_as_fresh(self):
        w = _w()
        del w["fetchedAt"]
        assert _fields(w).now == "45°F"

    @pytest.mark.parametrize("bad", [True, False, 10**400])
    def test_booleans_and_overflowing_numbers_are_not_temperatures(self, bad):
        """JSON `true` used to paint as 1°; a JSON integer past float range
        raised OverflowError and killed the frame."""
        assert lc._format_temp(bad, "°F") is None
        assert _fields(_w(temperatureNow=bad)).now is None

    @pytest.mark.parametrize(("cur", "pos"), [(30, 0.0), (60, 1.0), (43, 0.5)])
    def test_the_dot_is_clamped_to_the_bar(self, cur, pos):
        assert _fields(_w(temperatureNow=cur)).range_pos == pytest.approx(pos)

    def test_equal_high_and_low_centre_the_dot(self):
        assert _fields(_w(temperatureMax=40, temperatureMin=40, temperatureNow=40), "°C").range_pos == 0.5


def _ink_box(img):
    return Image.eval(img.convert("L"), lambda v: 255 - v).getbbox()


def _cell(**kw):
    img = Image.new("1", lc.DISPLAY_SIZE, 1)
    lc._compose_masthead(img, ImageDraw.Draw(img), "Fri, December 04", icon_path=None, **kw)
    return img.crop((0, 0, lc.WEATHER_DIVIDER_X - lc.DIVIDER_WIDTH // 2, lc.RULE_TOP))


EXTREMES = [f"{n}°{u}" for n in (-99, -88, 108, 188, 199) for u in ("F", "C")]
BARE = ["-99°", "-88°", "108°", "188°", "199°"]


class TestBarLayoutFits:
    @pytest.mark.parametrize("now", EXTREMES)
    @pytest.mark.parametrize(("hi", "lo"), [("199°", "-99°"), ("188°", "-88°"), ("108°", "-88°")])
    def test_ink_stays_inside_the_weather_cell(self, now, hi, lo):
        """Every ink pixel clear of the vertical rule and above the horizontal
        one, for the widest strings the strip can be handed."""
        box = _ink_box(_cell(temp_high=hi, temp_low=lo, temp_now=now, range_pos=1.0))
        assert box is not None
        x0, y0, x1, y1 = box
        assert x0 >= lc.LOCKUP_MIN_X
        assert x1 <= lc.WEATHER_CELL_RIGHT - 2
        assert y1 <= lc.RULE_TOP - lc.RULE_CLEARANCE

    def test_the_current_reading_fits_its_column_over_the_whole_band(self):
        mh = lc._masthead_metrics()
        probe = ImageDraw.Draw(Image.new("1", (4, 4)))
        widest = max(
            probe.textbbox((0, 0), f"{n}°{u}", font=mh["now_font"])[2]
            for n in range(lc.TEMP_BAND[0], lc.TEMP_BAND[1] + 1)
            for u in ("F", "C")
        )
        assert widest <= lc.NOW_COL_RIGHT - lc.NOW_COL_LEFT

    def test_the_bar_keeps_a_visible_length_with_the_widest_labels(self):
        mh = lc._masthead_metrics()
        probe = ImageDraw.Draw(Image.new("1", (4, 4)))
        widest = max(probe.textbbox((0, 0), s, font=mh["range_font"])[2] for s in BARE)
        bar = (lc.NOW_COL_RIGHT - lc.NOW_COL_LEFT) - 2 * widest - 2 * lc.RANGE_LABEL_GAP
        assert bar >= 4 * lc.RANGE_DOT_R

    @pytest.mark.parametrize(("out_of_range", "edge"), [(1.6, 1.0), (-0.6, 0.0)])
    def test_the_dot_never_leaves_the_bar(self, out_of_range, edge):
        kw = {"temp_high": "199°", "temp_low": "-99°", "temp_now": "45°F"}
        assert _cell(range_pos=out_of_range, **kw).tobytes() == _cell(range_pos=edge, **kw).tobytes(), (
            "an out-of-range position must draw exactly the clamped dot"
        )

    @pytest.mark.parametrize(("hi", "lo"), [("64°", "41°"), ("-3°", "-12°"), ("199°", "-99°")])
    @pytest.mark.parametrize("edge", [0.0, 1.0])
    def test_a_dot_at_either_end_stays_on_the_bar(self, hi, lo, edge):
        """Bench glass check, 2026-12-06: a reading at or past the low/high put
        the dot's ink 1px from the label (`-12°●`, `●64°`). The dot's ink is
        what the edge frame has and the centred frame lacks; all of it must lie
        within the bar's own ends."""
        kw = {"temp_high": hi, "temp_low": lo, "temp_now": "45°F"}
        at_edge, centred = _cell(range_pos=edge, **kw), _cell(range_pos=0.5, **kw)
        w, h = at_edge.size
        xs = [x for y in range(h) for x in range(w) if at_edge.getpixel((x, y)) == 0 and centred.getpixel((x, y)) != 0]
        assert xs, "the edge dot drew nothing"
        font = lc._masthead_metrics()["range_font"]
        probe = ImageDraw.Draw(Image.new("1", (4, 4)))
        bar_x0 = lc.NOW_COL_LEFT + probe.textbbox((0, 0), lo, font=font)[2] + lc.RANGE_LABEL_GAP
        bar_x1 = lc.NOW_COL_RIGHT - probe.textbbox((0, 0), hi, font=font)[2] - lc.RANGE_LABEL_GAP
        assert bar_x0 <= min(xs) and max(xs) <= bar_x1, "the dot overhangs the bar towards a label"

    @pytest.mark.parametrize("now", EXTREMES)
    def test_the_current_reading_clears_the_bar_and_the_top_edge(self, now):
        mh = lc._masthead_metrics()
        probe = ImageDraw.Draw(Image.new("1", (4, 4)))
        _, top, _, bottom = probe.textbbox((0, lc.NOW_BASELINE), now, font=mh["now_font"], anchor="ls")
        assert top >= 0
        assert bottom < lc.RANGE_BAR_Y - lc.RANGE_DOT_R - 2, "the reading would sit on the dot"
        label_top = probe.textbbox((0, lc.RANGE_BAR_Y + lc.RANGE_DOT_R), "199°", font=mh["range_font"], anchor="ls")[1]
        assert bottom < label_top - 2, "the reading would touch the low/high labels"

    def test_the_current_reading_alone_still_draws_the_rule(self):
        img = Image.new("1", lc.DISPLAY_SIZE, 1)
        lc._compose_masthead(img, ImageDraw.Draw(img), "Fri, December 04", None, None, None, temp_now="45°F")
        assert img.getpixel((lc.WEATHER_DIVIDER_X, 10)) == 0

    def test_the_two_line_layout_is_unchanged_without_a_current_reading(self):
        a = Image.new("1", lc.DISPLAY_SIZE, 1)
        b = Image.new("1", lc.DISPLAY_SIZE, 1)
        lc._compose_masthead(a, ImageDraw.Draw(a), "Fri, December 04", "47°F", "39°F", None)
        lc._compose_masthead(b, ImageDraw.Draw(b), "Fri, December 04", "47°F", "39°F", None, temp_now=None)
        assert a.tobytes() == b.tobytes()
        assert _ink_box(_cell(temp_high="47°F", temp_low="39°F")) != _ink_box(
            _cell(temp_high="47°", temp_low="39°", temp_now="45°F", range_pos=0.5)
        )


# ── update.sh: the fleet TTL migration ───────────────────────────────────


def _fn(name):
    body = UPDATE_SH.read_text()
    assert body.count(f"{name}() {{") == 1, name
    start = body.index(f"{name}() {{")
    return body[start : body.index("\n}\n", start) + 3]


def _migrate(tmp_path, env_body=None, *, lock_wait=None, finalize_fails=False):
    install = tmp_path / "install"
    install.mkdir(exist_ok=True)
    env = install / "env.sh"
    if env_body is not None:
        env.write_text(env_body)
    marker = tmp_path / "weather-ttl-migrated"
    program = (
        "set -u\n"
        'log_info() { echo "[INFO] $1"; }\n'
        'log_warn() { echo "[WARN] $1"; }\n'
        f'source "{REPO_ROOT}/scripts/lib/state.sh"\n'
        f"INSTALL_DIR={install}\n"
        f"WEATHER_TTL_MIGRATED_FILE={marker}\n"
        + (f"export LITCLOCK_ENV_LOCK_WAIT={lock_wait}\n" if lock_wait is not None else "")
        + f"{_fn('_atomic_write_env_sh_finalize_from_body')}"
        + ("_atomic_write_env_sh_finalize_from_body() { return 1; }\n" if finalize_fails else "")
        + f"{_fn('_weather_ttl_migrate_locked')}"
        f"{_fn('_weather_ttl_migrate')}"
        "_weather_ttl_migrate\n"
        'echo "REACHED_END rc=$?"\n'
    )
    r = subprocess.run(["bash", "-c", program], cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
    assert "REACHED_END rc=0" in r.stdout, r.stdout + r.stderr
    return r.stdout, (env.read_text() if os.access(env, os.R_OK) else None), marker


ENV = "export WEATHER_UNITS=imperial\nexport WEATHER_TTL=3600\nexport ALLOW_NSFW_QUOTES=false\n"


class TestDebugLoggingKeepsTheKeyOut:
    def test_urllib3_request_lines_stay_off_at_debug(self, monkeypatch):
        """urllib3 logs each request line, query string included, at DEBUG,
        and OpenWeatherMap's key is in the query (litclock-dev#992 port review)."""
        import logging

        import log

        root, lib = logging.getLogger(), logging.getLogger("urllib3")
        saved = (root.level, lib.level)
        monkeypatch.setenv("LOG_LEVEL", "DEBUG")
        try:
            root.setLevel(logging.DEBUG)
            log.setup_logging()
            assert logging.getLogger().isEnabledFor(logging.DEBUG), "the owner's DEBUG still applies"
            assert not logging.getLogger("urllib3.connectionpool").isEnabledFor(logging.DEBUG)
        finally:
            root.setLevel(saved[0])
            lib.setLevel(saved[1])


class TestWeatherTtlMigration:
    def test_the_seeded_default_moves_to_900_once(self, tmp_path):
        out, after, marker = _migrate(tmp_path, ENV)
        assert after == ENV.replace("WEATHER_TTL=3600", "WEATHER_TTL=900")
        assert "moved from 3600 to 900" in out
        assert marker.exists()

    def test_an_owner_who_sets_3600_again_keeps_it(self, tmp_path):
        """Once per clock: the next update must not override the owner."""
        _migrate(tmp_path, ENV)
        out, after, _ = _migrate(tmp_path, ENV)
        assert after == ENV
        assert "Weather refresh" not in out

    def test_a_clock_not_on_3600_is_recorded_and_left_alone_for_good(self, tmp_path):
        body = ENV.replace("3600", "1800")
        _, after, marker = _migrate(tmp_path, body)
        assert after == body and marker.exists()
        _, after, _ = _migrate(tmp_path, ENV)  # the owner later picks 3600
        assert after == ENV

    def test_indentation_is_kept(self, tmp_path):
        _, after, _ = _migrate(tmp_path, "export A=1\n\texport WEATHER_TTL=3600\n")
        assert after == "export A=1\n\texport WEATHER_TTL=900\n"

    @pytest.mark.parametrize(
        "body",
        [
            "export WEATHER_TTL=1800\n",  # an owner's value
            "export WEATHER_TTL=3600\nexport WEATHER_TTL=600\n",  # a later override wins when sourced
            "export WEATHER_TTL=3600\nWEATHER_TTL=600\n",  # a bare override too
            "WEATHER_TTL=3600\n",  # bare: never reached the painter anyway
            "export WEATHER_TTL=36000\n",
            "# export WEATHER_TTL=3600\n",  # prose
        ],
    )
    def test_anything_but_the_seeded_default_is_left_alone(self, tmp_path, body):
        _, after, marker = _migrate(tmp_path, body)
        assert after == body
        assert marker.exists(), "decided once; not re-logged every week"

    def test_a_failed_rewrite_records_nothing_and_retries_next_tick(self, tmp_path):
        out, after, marker = _migrate(tmp_path, ENV, finalize_fails=True)
        assert after == ENV
        assert "did not complete" in out
        assert not marker.exists(), "a failed rewrite must not stop the next tick from trying"

    def test_a_held_lock_leaves_env_sh_alone_and_retries_next_tick(self, tmp_path):
        install = tmp_path / "install"
        install.mkdir()
        (install / "env.sh").write_text(ENV)
        holder = subprocess.Popen(["flock", str(install / "env.sh.lock"), "sleep", "30"])
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                probe = subprocess.run(["flock", "-n", str(install / "env.sh.lock"), "true"], capture_output=True)
                if probe.returncode != 0:
                    break
                time.sleep(0.05)
            out, after, marker = _migrate(tmp_path, lock_wait=1)
        finally:
            holder.kill()
            holder.wait()
        assert after == ENV
        assert "locked by another writer" in out
        assert not marker.exists(), "a lock timeout decides nothing; the next tick retries"

    def test_an_unreadable_env_sh_decides_nothing(self, tmp_path):
        """A read error must not be recorded as 'not needed' for good."""
        if os.geteuid() == 0:
            pytest.skip("root reads a mode-000 file")
        install = tmp_path / "install"
        install.mkdir()
        env = install / "env.sh"
        env.write_text(ENV)
        env.chmod(0)
        try:
            out, _, marker = _migrate(tmp_path)
        finally:
            env.chmod(0o644)
        assert env.read_text() == ENV
        assert not marker.exists()

    def test_runs_in_the_keep_arm_and_not_while_rolling_back(self):
        text = UPDATE_SH.read_text()
        call = text.index("        _weather_ttl_migrate\n")
        assert text.rindex('if [[ "${ROLLBACK_MODE:-0}" -ne 1 ]]; then', 0, call) > text.rindex(
            "_runtime_render_migrate\n", 0, call
        )
        assert text.index('log_error "Smoke test failed (exit $smoke_rc)', call) > call


def test_every_seeder_writes_900():
    for rel in ("env.sh.sample", "scripts/lib/state.sh", "scripts/first-boot.sh", "README.md"):
        text = (REPO_ROOT / rel).read_text()
        assert "export WEATHER_TTL=900\n" in text, rel
        assert "export WEATHER_TTL=3600" not in text, rel


def test_a_reset_clears_the_back_off_markers():
    """They are named after the coordinates a reset just cleared."""
    text = (REPO_ROOT / "scripts" / "reset-setup.sh").read_text()
    assert "rm -f /run/litclock/weather-cache*.json.failed" in text
