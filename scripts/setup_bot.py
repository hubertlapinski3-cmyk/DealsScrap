#!/usr/bin/env python3
"""Connect the Telegram bot: ask for the token, find the owner's chat, write .env and send a test message.

Called by install.sh. The token is typed without echo, goes only to Telegram and to .env, and is never printed.
The chat is the one that sends back a random code, so that nobody else who writes to the bot can be picked.
"""

from __future__ import annotations

import asyncio
import getpass
import os
import re
import secrets
import sys
import time
from collections.abc import Callable
from pathlib import Path

import _bootstrap
from dotenv import dotenv_values

from miele_monitor.notify import TelegramClient, TelegramError

WAIT_S = 600
KEYS = ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")


def write_env(path: Path, values: dict[str, str]) -> None:
    """Set the given keys, keep every other line, and leave the file readable by its owner only."""
    source = path if path.exists() else path.with_name(".env.example")
    lines = source.read_text(encoding="utf-8").splitlines() if source.exists() else []
    left = dict(values)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in left:
            lines[i] = f"{key}={left.pop(key)}"
    lines += [f"{k}={v}" for k, v in left.items()]
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    tmp.replace(path)


async def check_token(token: str, make: Callable[[str], TelegramClient]) -> tuple[TelegramClient | None, str]:
    """(client, bot name), or (None, reason in French)."""
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{30,}", token):
        return None, "Ce n'est pas un token complet. Il ressemble à 123456789:AAH..., copie toute la ligne."
    tg = make(token)
    try:
        return tg, str((await tg.get_me()).get("username"))
    except TelegramError as e:
        await tg.aclose()
        if e.error_code in (401, 404):
            return None, "Telegram refuse ce token. Copie le dernier token donné par @BotFather."
        return None, f"Telegram ne répond pas : {e}"


async def wait_for_code(tg: TelegramClient, code: str, wait_s: float = WAIT_S) -> str | None:
    """Id of the private chat that sends the code; the messages read are not handled again by the bot."""
    end, offset = time.monotonic() + wait_s, None
    while time.monotonic() < end:
        for u in await tg.get_updates(offset=offset, timeout_s=20):
            offset = u["update_id"] + 1
            msg = u.get("message") or {}
            chat = msg.get("chat") or {}
            if chat.get("type") == "private" and code in str(msg.get("text") or "").split():
                await tg.get_updates(offset=offset, timeout_s=0)
                return str(chat["id"])
    return None


async def main(env: Path = _bootstrap.ROOT / ".env", ask: Callable[[str], str] = getpass.getpass,
               make: Callable[[str], TelegramClient] = TelegramClient) -> int:
    old = dotenv_values(env) if env.exists() else {}
    old_token, old_chat = (str(old.get(k) or "").strip() for k in KEYS)
    tg = None
    while tg is None:
        hint = " (ou Entrée pour garder celui déjà enregistré)" if old_token else ""
        token = ask(f"\nColle le token du bot{hint}, puis Entrée. Rien ne s'affiche, c'est normal : ").strip() or old_token
        tg, name = await check_token(token, make)
        if tg is None:
            print(name)
    try:
        print(f"Token accepté : @{name}")
        chat = old_chat if token == old_token else ""
        if not chat:
            code = str(secrets.randbelow(900000) + 100000)
            print(f"\nDans Telegram, ouvre https://t.me/{name} , appuie sur Démarrer, puis envoie ce code : {code}")
            print("J'attends ton message (10 minutes au maximum)...")
            chat = await wait_for_code(tg, code) or ""
            if not chat:
                print("Aucun code reçu. Relance ./install.sh pour recommencer.")
                return 1
        write_env(env, {KEYS[0]: token, KEYS[1]: chat})
        await tg.send_message(chat, "Bot connecté. Les meilleurs deals arrivent après la première recherche.")
        print("Bot connecté : un message de test est arrivé dans Telegram.")
        return 0
    except TelegramError as e:
        print(f"Erreur Telegram : {e}")
        if e.error_code == 409:
            print("Le bot tourne déjà ailleurs. Arrête-le, puis relance ./install.sh.")
        return 1
    finally:
        await tg.aclose()


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main()))
    except (KeyboardInterrupt, EOFError):
        print("\nInstallation interrompue. Relance ./install.sh pour recommencer.")
        sys.exit(1)
