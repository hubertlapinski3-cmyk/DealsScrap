#!/usr/bin/env python3
"""Send two formatted sample alerts (a known-year one and an unknown-year one) to TELEGRAM_CHAT_ID.

Run after filling TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env:
    python scripts/test_alert.py
"""

from __future__ import annotations

import asyncio
import sys

import _bootstrap  # noqa: F401

from miele_monitor.alerts import KIND_NEW, Alert
from miele_monitor.classify import Classification
from miele_monitor.config import ConfigError, load_secrets
from miele_monitor.logsetup import setup_logging
from miele_monitor.models import PRICE_BID_FROM, PRICE_FIXED, Listing
from miele_monitor.notify import TelegramClient, TelegramError
from miele_monitor.pipeline import Candidate
from miele_monitor.year import LIKELY, UNKNOWN, YearResult


def samples() -> list[Alert]:
    known = Candidate(
        Listing(source="2ememain", listing_id="test1", url="https://www.2ememain.be/",
                title="[TEST] Miele W1 WWD 320 WPS 8 kg <sample> & co", price_eur=450.0, price_type=PRICE_FIXED,
                location="Brussel", distance_km=4.0),
        Classification("washer", "category", ["wasmachine"]),
        YearResult(LIKELY, 2021, "bought 2021", "WWD320"))
    unknown = Candidate(
        Listing(source="2ememain", listing_id="test2", url="https://www.2ememain.be/",
                title="[TEST] Sèche-linge Miele pompe à chaleur", description="Très bon état, fonctionne parfaitement",
                price_eur=220.0, price_type=PRICE_BID_FROM, location="Jette", distance_km=6.0),
        Classification("dryer", "category", ["sèche-linge"]),
        YearResult(UNKNOWN, None, "", "TCF620"))
    return [Alert(KIND_NEW, known), Alert(KIND_NEW, unknown)]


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
