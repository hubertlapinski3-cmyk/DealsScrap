"""Telegram Bot API over plain HTTPS.

The token only ever appears inside the request URL built here. httpx's own
URL logging is silenced by secrets.install_log_redaction(), and every error
raised from this module has the token redacted.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from typing import Any

import httpx

from miele_monitor.secrets import redact, register_secret

log = logging.getLogger(__name__)

API_BASE = "https://api.telegram.org"
CAPTION_MAX = 1024
MESSAGE_MAX = 4096


class TelegramError(RuntimeError):
    def __init__(self, message: str, error_code: int | None = None) -> None:
        super().__init__(redact(message))
        self.error_code = error_code


def esc(text: object) -> str:
    """Escape untrusted text for parse_mode=HTML."""
    return html.escape(str(text), quote=True)


def truncate_html_safe(plain: str, limit: int) -> str:
    """Truncate plain (unescaped) text so that its escaped form fits in limit."""
    if len(esc(plain)) <= limit:
        return plain
    out = plain[:limit]
    while out and len(esc(out + "…")) > limit:
        out = out[:-1]
    return out + "…"


class TelegramClient:
    def __init__(
        self,
        token: str,
        *,
        client: httpx.AsyncClient | None = None,
        min_interval_s: float = 1.0,
        max_retries: int = 3,
    ) -> None:
        register_secret(token)
        self._token = token
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(70.0, connect=15.0))
        self._own_client = client is None
        self._min_interval = min_interval_s
        self._max_retries = max_retries
        self._lock = asyncio.Lock()
        self._last_send = 0.0

    def __repr__(self) -> str:
        return "TelegramClient(token=***)"

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    async def call(self, method: str, data: dict[str, Any] | None = None, files: dict[str, Any] | None = None,
                   timeout: float | None = None) -> Any:
        url = f"{API_BASE}/bot{self._token}/{method}"
        for attempt in range(self._max_retries + 1):
            try:
                if files:
                    r = await self._client.post(url, data=data, files=files, timeout=timeout)
                else:
                    r = await self._client.post(url, json=data or {}, timeout=timeout)
            except httpx.HTTPError as e:
                if attempt >= self._max_retries:
                    raise TelegramError(f"{method}: network error {type(e).__name__}: {e}") from None
                await asyncio.sleep(2 ** attempt)
                continue
            try:
                body = r.json()
            except ValueError:
                body = {"ok": False, "description": f"non-JSON response, HTTP {r.status_code}"}
            if body.get("ok"):
                return body.get("result")
            code = body.get("error_code", r.status_code)
            if code == 429 and attempt < self._max_retries:
                retry_after = float((body.get("parameters") or {}).get("retry_after", 5))
                log.warning("telegram rate limited on %s, retry after %.0fs", method, retry_after)
                await asyncio.sleep(min(retry_after, 300) + 0.5)
                continue
            if 500 <= int(code) < 600 and attempt < self._max_retries:
                await asyncio.sleep(2 ** attempt)
                continue
            raise TelegramError(f"{method}: {code} {body.get('description', '')}", int(code))
        raise TelegramError(f"{method}: retries exhausted")

    async def _throttle(self) -> None:
        wait = self._last_send + self._min_interval - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        self._last_send = time.monotonic()

    async def send_message(self, chat_id: str, text_html: str, *, disable_preview: bool = False) -> Any:
        async with self._lock:
            await self._throttle()
            return await self.call("sendMessage", {
                "chat_id": chat_id,
                "text": text_html[:MESSAGE_MAX],
                "parse_mode": "HTML",
                "link_preview_options": {"is_disabled": disable_preview},
            })

    async def send_photo(self, chat_id: str, photo: str | bytes, caption_html: str) -> Any:
        """photo is a URL (str) or PNG bytes (e.g. a screenshot)."""
        if len(caption_html) > CAPTION_MAX:
            raise ValueError("caption exceeds 1024 characters; format with a caption budget")
        async with self._lock:
            await self._throttle()
            if isinstance(photo, bytes):
                return await self.call(
                    "sendPhoto",
                    {"chat_id": chat_id, "caption": caption_html, "parse_mode": "HTML"},
                    files={"photo": ("screenshot.png", photo, "image/png")},
                )
            return await self.call("sendPhoto", {
                "chat_id": chat_id, "photo": photo, "caption": caption_html, "parse_mode": "HTML",
            })

    async def send_alert(self, chat_id: str, caption_html: str, text_html: str, image_url: str | None) -> Any:
        """sendPhoto with caption when there is an image; fall back to sendMessage if the photo fails."""
        if image_url:
            try:
                return await self.send_photo(chat_id, image_url, caption_html)
            except TelegramError as e:
                if e.error_code != 400:
                    raise
                log.info("sendPhoto rejected (%s), falling back to sendMessage", e)
        return await self.send_message(chat_id, text_html)

    async def get_updates(self, offset: int | None = None, timeout_s: int = 0) -> list[dict[str, Any]]:
        data: dict[str, Any] = {"timeout": timeout_s, "allowed_updates": ["message"]}
        if offset is not None:
            data["offset"] = offset
        return await self.call("getUpdates", data, timeout=timeout_s + 15)

    async def download(self, file_id: str, max_bytes: int = 8_000_000) -> bytes:
        """A file sent to the bot. The URL holds the token, so errors never carry it."""
        info = await self.call("getFile", {"file_id": file_id})
        path = info.get("file_path") if isinstance(info, dict) else None
        if not isinstance(path, str) or int(info.get("file_size") or 0) > max_bytes:
            raise TelegramError("getFile: file missing or too large")
        try:
            r = await self._client.get(f"{API_BASE}/file/bot{self._token}/{path}")
        except httpx.HTTPError as e:
            raise TelegramError(f"file download: network error {type(e).__name__}") from None
        if r.status_code != 200 or len(r.content) > max_bytes:
            raise TelegramError(f"file download: HTTP {r.status_code}, {len(r.content)} bytes")
        return r.content

    async def get_me(self) -> dict[str, Any]:
        return await self.call("getMe")

