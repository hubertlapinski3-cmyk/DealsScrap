import logging

import httpx
import pytest
import respx

from miele_monitor.notify import CAPTION_MAX, TelegramClient, TelegramError, esc, truncate_html_safe
from miele_monitor.secrets import RedactingFilter, install_log_redaction, redact, register_secret
from tests.conftest import FAKE_TOKEN

BASE = f"https://api.telegram.org/bot{FAKE_TOKEN}"


def test_redact_registered_and_shaped():
    register_secret(FAKE_TOKEN)
    assert FAKE_TOKEN not in redact(f"url {BASE}/sendMessage failed")
    assert "***" in redact("token 987654321:ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789ab in text")


def test_log_filter_redacts(caplog):
    register_secret(FAKE_TOKEN)
    logger = logging.getLogger("t.redact")
    caplog.handler.addFilter(RedactingFilter())
    with caplog.at_level(logging.INFO):
        logger.info("POST %s/getMe", BASE)
    assert FAKE_TOKEN not in caplog.text and "bot***" in caplog.text


def test_httpx_logger_silenced():
    install_log_redaction()
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING


def test_escape_and_truncate():
    assert esc('<b>&"') == "&lt;b&gt;&amp;&quot;"
    t = truncate_html_safe("&" * 50, 20)
    assert len(esc(t)) <= 20 and t.endswith("…")
    assert truncate_html_safe("short", 20) == "short"


@respx.mock
async def test_send_message_ok():
    route = respx.post(f"{BASE}/sendMessage").mock(return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}))
    tg = TelegramClient(FAKE_TOKEN, min_interval_s=0)
    res = await tg.send_message("42", "<b>hi</b>")
    assert res == {"message_id": 1}
    body = route.calls.last.request.content.decode()
    assert '"parse_mode":"HTML"' in body.replace(" ", "")
    await tg.aclose()


@respx.mock
async def test_429_retry_after(monkeypatch):
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr("miele_monitor.notify.asyncio.sleep", fake_sleep)
    respx.post(f"{BASE}/sendMessage").mock(side_effect=[
        httpx.Response(429, json={"ok": False, "error_code": 429, "description": "Too Many Requests", "parameters": {"retry_after": 3}}),
        httpx.Response(200, json={"ok": True, "result": {}}),
    ])
    tg = TelegramClient(FAKE_TOKEN, min_interval_s=0)
    await tg.send_message("42", "x")
    assert any(s >= 3 for s in sleeps)
    await tg.aclose()


@respx.mock
async def test_error_has_no_token():
    respx.post(f"{BASE}/getMe").mock(side_effect=httpx.ConnectError(f"boom {BASE}"))
    tg = TelegramClient(FAKE_TOKEN, min_interval_s=0, max_retries=0)
    with pytest.raises(TelegramError) as ei:
        await tg.get_me()
    assert FAKE_TOKEN not in str(ei.value)
    await tg.aclose()


@respx.mock
async def test_photo_falls_back_to_message():
    respx.post(f"{BASE}/sendPhoto").mock(return_value=httpx.Response(400, json={"ok": False, "error_code": 400, "description": "wrong file"}))
    msg = respx.post(f"{BASE}/sendMessage").mock(return_value=httpx.Response(200, json={"ok": True, "result": {"m": 1}}))
    tg = TelegramClient(FAKE_TOKEN, min_interval_s=0)
    assert await tg.send_alert("42", "cap", "text", "https://img/x.jpg") == {"m": 1}
    assert msg.called
    await tg.aclose()


async def test_caption_limit_enforced():
    tg = TelegramClient(FAKE_TOKEN, min_interval_s=0)
    with pytest.raises(ValueError):
        await tg.send_photo("42", "https://img", "x" * (CAPTION_MAX + 1))
    await tg.aclose()


def test_traceback_redacted():
    from miele_monitor.logsetup import RedactingFormatter

    register_secret(FAKE_TOKEN)
    try:
        raise RuntimeError(f"failed {BASE}/getUpdates")
    except RuntimeError:
        import sys

        rec = logging.LogRecord("x", logging.ERROR, __file__, 1, "boom", None, sys.exc_info())
    out = RedactingFormatter("%(message)s").format(rec)
    assert "RuntimeError" in out and FAKE_TOKEN not in out
