import logging
import os


def setup_logging():
    level_name = os.environ.get("LOG_LEVEL", "WARNING").upper()
    level = getattr(logging, level_name, logging.WARNING)
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s: %(message)s")
    # urllib3 logs every request line, query string included, at DEBUG, and
    # OpenWeatherMap puts its API key in the query (`appid=`). LOG_LEVEL=DEBUG
    # must not write that key to the journal (litclock-dev#992 port review).
    logging.getLogger("urllib3").setLevel(max(level, logging.INFO))
