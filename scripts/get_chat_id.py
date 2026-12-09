#!/usr/bin/env python3
"""Print chat ids that have messaged the bot, so you can fill TELEGRAM_CHAT_ID.

1. Open Telegram, send any message to the bot (e.g. /start).
2. Run: python scripts/get_chat_id.py
It reads getUpdates only; it sends nothing. Do not run it while the
monitor service is running (both would consume the same update queue).
"""

from __future__ import annotations

import asyncio
import sys

import _bootstrap  # noqa: F401

from miele_monitor.config import ConfigError, load_secrets
from miele_monitor.logsetup import setup_logging
from miele_monitor.notify import TelegramClient, TelegramError


async def main() -> int:
    setup_logging()
    try:
        secrets = load_secrets(_bootstrap.ROOT / ".env")
    except ConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    tg = TelegramClient(secrets.bot_token)
    try:
        me = await tg.get_me()
        print(f"bot: @{me.get('username')}")
        updates = await tg.get_updates(timeout_s=0)
    except TelegramError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        await tg.aclose()
    seen: dict[int, str] = {}
    for u in updates:
        msg = u.get("message") or {}
        chat = msg.get("chat") or {}
        if "id" in chat:
            label = chat.get("username") or chat.get("title") or " ".join(
                x for x in (chat.get("first_name"), chat.get("last_name")) if x)
            seen[chat["id"]] = f"{chat.get('type', '?')}  {label}"
    if not seen:
        print("no messages found: send /start to the bot in Telegram, then run this again")
        return 1
    print("chat_id          type     name")
    for cid, label in seen.items():
        print(f"{cid:<16} {label}")
    print("\nput the chosen id in .env as TELEGRAM_CHAT_ID=<id>")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
