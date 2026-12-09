#!/usr/bin/env python3
"""Send two formatted sample alerts (a known-year one and an unknown-year one) to TELEGRAM_CHAT_ID.

Run after filling TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env:
    python scripts/test_alert.py
"""

from __future__ import annotations

import asyncio
import sys

import _bootstrap  # noqa: F401

from miele_monitor.config import ConfigError, load_secrets
from miele_monitor.logsetup import setup_logging
from miele_monitor.notify import TelegramClient, TelegramError
from miele_monitor.service import sample_alerts


def samples():  # noqa: ANN201
    return sample_alerts()


async def main() -> int:
    setup_logging()
    try:
        secrets = load_secrets(_bootstrap.ROOT / ".env", require_chat=True)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    tg = TelegramClient(secrets.bot_token)
    try:
        for a in samples():
            await tg.send_message(secrets.chat_id or "", a.html(), disable_preview=True)
    except TelegramError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        await tg.aclose()
    print("2 sample alerts sent")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
