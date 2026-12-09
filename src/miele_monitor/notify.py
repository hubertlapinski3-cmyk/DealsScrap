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

    async def get_me(self) -> dict[str, Any]:
        return await self.call("getMe")


# ---------------------------------------------------------------- alert formatting

SOURCE_TAGS = {"2ememain": "2ememain", "facebook": "FB"}
TYPE_LABELS = {"washer": "Washer", "dryer": "Dryer", "washer_dryer": "Washer-dryer", "fridge": "Fridge",
               "freezer": "Freezer", "wine_cooler": "Wine cooler"}


def _price_text(price: float | None, price_type: str) -> str:
    from miele_monitor.models import PRICE_BID_FROM, PRICE_FREE

    if price_type == PRICE_FREE:
        return "free"
    if price is None:
        return "price on request"
    p = f"€ {price:,.0f}".replace(",", ".")
    return f"bid from {p}" if price_type == PRICE_BID_FROM else p


def alert_lines(*, kind: str, source: str, type_: str, model_code: str | None, price: float | None,
                price_type: str, old_price: float | None, deal_pct: float | None, year_label: str,
                location: str, distance_km: float | None, title: str) -> list[tuple[str, bool]]:
    """(text, is_bold) lines; the title and link are added by the caller-specific formatter."""
    head = f"[{kind}] {SOURCE_TAGS.get(source, source)}"
    what = TYPE_LABELS.get(type_, type_) + (f" · {model_code}" if model_code else "")
    price_line = _price_text(price, price_type)
    if old_price is not None and price is not None:
        price_line += f" (was € {old_price:,.0f})".replace(",", ".")
    if deal_pct is not None:
        price_line += f" · {deal_pct:.0f}% of median"
    where = location or "location unknown"
    if distance_km is not None:
        where += f" · {distance_km:.0f} km"
    return [(head, True), (what, False), (price_line, False), (f"Year: {year_label}", False), (where, False)]


def format_alert_html(lines: list[tuple[str, bool]], title: str, url: str, limit: int = CAPTION_MAX) -> str:
    """HTML caption within `limit` characters; the title is truncated first, the link is always kept."""
    head = "\n".join(f"<b>{esc(t)}</b>" if bold else esc(t) for t, bold in lines)
    link = f'<a href="{esc(url)}">open listing</a>'
    budget = limit - len(head) - len(link) - 2
    t = truncate_html_safe(title, max(0, min(budget, 200)))
    return f"{head}\n{esc(t)}\n{link}" if t else f"{head}\n{link}"


def format_alert_text(lines: list[tuple[str, bool]], title: str, url: str) -> str:
    t = title if len(title) <= 120 else title[:119] + "…"
    return "\n".join(x for x, _ in lines) + f"\n{t}\n{url}"
