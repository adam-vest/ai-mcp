# lib/log.py — central logger so output verbosity is decided in ONE place.
import logging
import sys

LOGGER = logging.getLogger("ai_mcp")


def setup(cron: bool = False) -> None:
    """Configure the global log level.

    cron=True  -> show WARNING and above (mile markers, failures), hide
                  the noisy "still working/page N" heartbeat lines.
    cron=False -> show INFO and above (interactive mode).
    """
    logging.basicConfig(
        level=logging.WARNING if cron else logging.DEBUG,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,       # keep stdout clean for any actual data output
        force=True,
    )
    for noisy in ("httpx2", "httpcore2", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def debug(msg: str):
    LOGGER.debug(msg)


def info(msg: str):
    LOGGER.info(msg)


def warning(msg: str):
    LOGGER.warning(msg)
