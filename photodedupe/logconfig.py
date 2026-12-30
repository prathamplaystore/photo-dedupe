"""Logging setup.

A multi-hour scan over 50k files needs an auditable record, so everything goes
to a rotating-free plain log file next to the database at INFO. Only WARNING+
also goes to stderr, to keep the tqdm progress bar readable (spec: "Log
progress and errors to a file, not just stdout").
"""

from __future__ import annotations

import logging
from pathlib import Path


def setup_logging(db_path: str | Path, verbose: bool = False) -> Path:
    """Configure the ``photodedupe`` logger. Returns the log file path."""
    db_path = Path(db_path)
    log_path = db_path.with_suffix(db_path.suffix + ".log")

    logger = logging.getLogger("photodedupe")
    logger.setLevel(logging.DEBUG)
    for h in list(logger.handlers):
        try:
            h.close()
        except Exception:
            pass
    logger.handlers.clear()  # idempotent if called twice in one process

    fmt = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler()
    stream_handler.setLevel(logging.INFO if verbose else logging.WARNING)
    stream_handler.setFormatter(fmt)
    logger.addHandler(stream_handler)

    return log_path
