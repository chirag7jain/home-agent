"""Log files: everything in logs/home-agent.log, errors also in logs/errors.log. Both rotate by size.

Lines pass through a filter that removes card numbers and any value the agent filled or captured (passwords,
codes), in case one ever shows up in an error message.
"""

from __future__ import annotations

import logging
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .guards import _DIGITS_RUN, luhn_ok

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class RedactFilter(logging.Filter):
    def __init__(self, redact=None):
        super().__init__()
        self.redact = redact  # callable(str) -> str, e.g. the browser's SecretRegistry.redact

    def _clean(self, text: str) -> str:
        text = _DIGITS_RUN.sub(lambda m: "[card]" if luhn_ok(m.group(0)) else m.group(0), text)
        text = re.sub(r"sk-ant-[A-Za-z0-9_-]{10,}", "sk-ant-[hidden]", text)
        text = re.sub(r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,}", "[bot-token]", text)
        return self.redact(text) if self.redact else text

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._clean(record.getMessage())
        record.args = ()
        if record.exc_info:  # render the traceback now, so it can be cleaned too
            record.exc_text = self._clean(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


def setup_logging(log_dir: Path, redact=None, max_bytes: int = 5_000_000, backups: int = 5) -> RedactFilter:
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    flt = RedactFilter(redact)
    fmt = logging.Formatter(FORMAT)
    handlers = [logging.StreamHandler(sys.stderr),
                RotatingFileHandler(log_dir / "home-agent.log", maxBytes=max_bytes, backupCount=backups, encoding="utf-8")]
    errors = RotatingFileHandler(log_dir / "errors.log", maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    errors.setLevel(logging.ERROR)
    handlers.append(errors)
    for h in handlers:
        h.setFormatter(fmt)
        h.addFilter(flt)
        root.addHandler(h)
    for noisy in ("httpx", "httpcore", "telegram.ext.Updater", "anthropic._base_client"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return flt
