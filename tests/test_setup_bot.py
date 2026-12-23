"""Guided Telegram setup of install.sh."""

import stat
import sys

import pytest

from miele_monitor.notify import TelegramError

TOKEN = "123456789:AAFakeTokenForTestsOnly_abcdefghijklmnopq"


@pytest.fixture
def setup_bot(root, monkeypatch):
    monkeypatch.setattr(sys, "path", [str(root / "scripts"), *sys.path])
    import setup_bot

    return setup_bot


class TG:
    """The first message comes from a stranger who does not know the code."""

    def __init__(self, token):
        self.token, self.sent, self.reads = token, [], 0

    async def get_me(self):
        if self.token != TOKEN:
            raise TelegramError("getMe: 401 Unauthorized", 401)
        return {"username": "test_bot"}

    async def get_updates(self, offset=None, timeout_s=0):
        self.reads += 1
        if self.reads > 1:
            return []
        return [{"update_id": 1, "message": {"chat": {"id": 666, "type": "private"}, "text": "/start"}},
                {"update_id": 2, "message": {"chat": {"id": 42, "type": "private"}, "text": "500000"}}]

    async def send_message(self, chat, html):
        self.sent.append(chat)

    async def aclose(self):
        pass


async def test_setup_writes_env_for_the_owner_only(setup_bot, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(setup_bot.secrets, "randbelow", lambda n: 400000)
    env = tmp_path / ".env"
    env.write_text("# note\nTELEGRAM_BOT_TOKEN=\nTELEGRAM_CHAT_ID=\nEPREL_API_KEY=abc\n")
    answers = iter(["oops", TOKEN[:-1] + "X", TOKEN])
    made = []

    def make(token):
        made.append(TG(token))
        return made[-1]

    assert await setup_bot.main(env, lambda _: next(answers), make) == 0
    assert env.read_text() == f"# note\nTELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_CHAT_ID=42\nEPREL_API_KEY=abc\n"
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    assert made[-1].sent == ["42"] and TOKEN not in capsys.readouterr().out

    # Running it again with Enter keeps the bot and the chat without asking for a code.
    assert await setup_bot.main(env, lambda _: "", make) == 0
    assert made[-1].reads == 0 and "TELEGRAM_CHAT_ID=42" in env.read_text()
