#!/usr/bin/env python3
"""Send one formatted sample alert to TELEGRAM_CHAT_ID (needs .env filled in)."""

from __future__ import annotations

import asyncio
import sys

import _bootstrap  # noqa: F401

from miele_monitor.config import ConfigError, load_secrets
from miele_monitor.logsetup import setup_logging
from miele_monitor.notify import TelegramClient, TelegramError, esc

SAMPLE = (
    "<b>[TEST] 2ememain</b>\n"
    "Washer · WWD320\n"
    "€ 450 (fixed)\n"
    "Year: likely 2019+ (model WWD320)\n"
    "Brussel · 4 km\n"
    f"{esc('Miele W1 wasmachine WWD320 <test> & sample')}\n"
    '<a href="https://www.2ememain.be/">open listing</a>'
)


async def main() -> int:
    setup_logging()
    try:
        secrets = load_secrets(_bootstrap.ROOT / ".env", require_chat=True)
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    tg = TelegramClient(secrets.bot_token)
    try:
        await tg.send_message(secrets.chat_id or "", SAMPLE)
    except TelegramError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        await tg.aclose()
    print("sample alert sent")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
