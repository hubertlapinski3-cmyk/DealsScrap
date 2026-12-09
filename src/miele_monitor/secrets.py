"""Keep the bot token out of logs, exceptions and test output."""

from __future__ import annotations

import logging
import re

_SECRETS: set[str] = set()
_BOT_URL = re.compile(r"(/bot)\d+:[A-Za-z0-9_-]+")
_TOKEN_SHAPE = re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b")


def register_secret(value: str | None) -> None:
    if value and len(value) >= 8:
        _SECRETS.add(value)


def redact(text: str) -> str:
    for s in _SECRETS:
        if s in text:
            text = text.replace(s, "***")
    text = _BOT_URL.sub(r"\1***", text)
    return _TOKEN_SHAPE.sub("***", text)


class RedactingFilter(logging.Filter):
    """Rewrites every record so no handler ever sees a token."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 - malformed args: keep record as is
            return True
        clean = redact(msg)
        if clean != msg or record.args:
            record.msg = clean
            record.args = None
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        return True


def install_log_redaction() -> None:
    root = logging.getLogger()
    if not any(isinstance(f, RedactingFilter) for f in root.filters):
        root.addFilter(RedactingFilter())
    for h in root.handlers:
        if not any(isinstance(f, RedactingFilter) for f in h.filters):
            h.addFilter(RedactingFilter())
    # httpx logs full request URLs (which contain the bot token) at INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
