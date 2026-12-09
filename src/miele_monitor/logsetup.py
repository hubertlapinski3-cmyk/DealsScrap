"""Logging to stdout and a rotating file, with token redaction on every handler."""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from miele_monitor.secrets import install_log_redaction, redact

FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class RedactingFormatter(logging.Formatter):
    """Redacts the final text, tracebacks included (filters run before exc_text exists)."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def setup_logging(data_dir: Path | None = None, level: int = logging.INFO) -> None:
    root = logging.getLogger()
    root.setLevel(level)
    for h in list(root.handlers):
        root.removeHandler(h)
    out = logging.StreamHandler(sys.stdout)
    out.setFormatter(RedactingFormatter(FORMAT))
    root.addHandler(out)
    if data_dir is not None:
        data_dir.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(data_dir / "monitor.log", maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
        fh.setFormatter(RedactingFormatter(FORMAT))
        root.addHandler(fh)
    install_log_redaction()
