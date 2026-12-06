from __future__ import annotations

import logging
import re
from pathlib import Path

# api.data.gov keys travel as a query parameter, and requests puts the whole URL into its error messages ("... for
# url: ...?api_key=..."), so a failed call wrote the key into update.log and the cloud run logs (found 2026-12-05).
_KEY = re.compile(r"(api_key=)[^&\s'\"]+", re.I)


def redact(value) -> str:
    """str(value) with any api_key=... query value replaced."""
    return _KEY.sub(r"\1REDACTED", str(value))


class RedactFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = ()
        return True


def setup_logging(log_dir: Path, logger_name: str = "dataset_updater") -> logging.Logger:
    """Create or reuse a file+console logger for script entrypoints."""
    log_dir.mkdir(parents=True, exist_ok=True)
    log = logging.getLogger(logger_name)
    if log.handlers:
        return log

    log.setLevel(logging.DEBUG)

    fh = logging.FileHandler(log_dir / "update.log")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    fh.addFilter(RedactFilter())
    log.addHandler(fh)

    ch = logging.StreamHandler()
    ch.setLevel(logging.INFO)
    ch.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(ch)

    return log
