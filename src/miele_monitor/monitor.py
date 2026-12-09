"""One run of one source: fetch, evaluate, persist, decide alerts. And the Telegram side of alerts.

Alert rules:
- NEW: a listing not in the database that passes every filter. Never during the first run of a
  source (seeding stores everything silently).
- PRICE DROP: a listing already known whose price fell by at least alerts.price_drop_min_pct
  against the last alerted price (or the first seen price if never alerted) and that passes the
  filters now. The reference moves to the new price, so the same price never alerts twice.
- A decided alert stays pending in the database until it is sent, so a failed send is retried on
  the next run instead of being lost.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from miele_monitor.alerts import KIND_DROP, KIND_NEW, Alert
from miele_monitor.config import Config
from miele_monitor.models import APPLIANCE_TYPES
from miele_monitor.notify import TelegramClient, TelegramError, esc
from miele_monitor.pipeline import Candidate, Overrides, apply_year, detail_priority, evaluate, is_legacy_drop
from miele_monitor.sources.base import Source
from miele_monitor.store import Store
from miele_monitor.year import UNKNOWN, ModelKnowledge, ModelTable, Observation

log = logging.getLogger(__name__)


def load_overrides(store: Store) -> Overrides:
    mp = {t: float(v) for t in APPLIANCE_TYPES if (v := store.get_setting(f"max_price:{t}")) is not None}
    radius = store.get_setting("radius_km")
    unknown = store.get_setting("send_unknown_year")
    return Overrides(max_price_eur=mp or None, max_distance_km=float(radius) if radius is not None else None,
                     send_unknown_year=bool(unknown) if unknown is not None else None)


def knowledge(store: Store, table: ModelTable) -> ModelKnowledge:
    return ModelKnowledge(table, store.overrides(), store)


@dataclass
class RunOutcome:
    source: str
    fetched: int = 0
    new: int = 0
    alerts: list[Alert] = field(default_factory=list)
    seeded: int | None = None
    legacy_dropped: int = 0
    evidence_added: int = 0
    run_id: int = 0


async def run_source(src: Source, store: Store, cfg: Config, table: ModelTable, *,
                     now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> RunOutcome:
    """Raises the source's error after recording it in the runs table."""
    from zoneinfo import ZoneInfo

    t0 = now()
    run_id = store.start_run(src.name, t0)
    out = RunOutcome(src.name, run_id=run_id)
    try:
        listings = await src.fetch()
    except Exception as e:
        store.finish_run(run_id, now(), error=f"{type(e).__name__}: {e}"[:300])
        raise
    today = t0.astimezone(ZoneInfo(cfg.timezone)).date()
    ov = load_overrides(store)
    know = knowledge(store, table)
    seeding = not store.is_seeded(src.name)
    out.fetched = len(listings)

    new_keys = {x.key for x in listings if not store.exists(*x.key)}
    cands = [evaluate(x, cfg, know, today, ov) for x in listings]

    if not seeding:
        cap = int(cfg.sources.get(src.name).get("detail_fetch_cap", 10)) if cfg.sources.get(src.name) else 10
        for c in detail_priority([c for c in cands if c.listing.key in new_keys], cap):
            if await src.enrich(c.listing):
                apply_year(c, cfg, know, today, ov)

    ts = now()
    for c in cands:
        y = c.year
        if y and y.model_code and y.observation and not y.legacy:
            year, kind = y.observation
            out.evidence_added += store.add_evidence(
                Observation(y.model_code, year, kind, c.listing.source, c.listing.listing_id), ts)
    for c in cands:  # a second look with this run's evidence
        if c.passes and c.year and c.year.status == UNKNOWN:
            apply_year(c, cfg, know, today, ov)

    out.legacy_dropped = sum(is_legacy_drop(c) for c in cands)
    drop_pct = cfg.alerts.price_drop_min_pct
    by_key: dict[tuple[str, str], Candidate] = {}
    for c in cands:
        x = c.listing
        by_key[x.key] = c
        prev = store.get(*x.key)
        y = c.year
        is_new = store.upsert_listing(
            source=x.source, listing_id=x.listing_id, url=x.url, title=x.title, type_=c.classification.type,
            model_code=y.model_code if y else None, year_status=y.status if y else None,
            year_value=y.year if y else None, year_reason=y.reason if y else None, price_eur=x.price_eur,
            price_type=x.price_type, location=x.location, distance_km=x.distance_km, now=ts)
        out.new += is_new
        if seeding or not c.passes:
            continue
        if is_new:
            store.set_pending(*x.key, KIND_NEW)
        elif prev is not None and x.price_eur is not None:
            ref = prev.reference_price
            if ref is not None and ref > 0 and x.price_eur <= ref * (1 - drop_pct / 100.0):
                store.set_pending(*x.key, KIND_DROP, ref)

    # Pending alerts (this run's decisions plus earlier unsent ones that still pass).
    lsrc = src.listing_source_name
    for listing_id, kind, old_price in store.pending(lsrc):
        c = by_key.get((lsrc, listing_id))
        if c is None or not c.passes:
            continue
        out.alerts.append(Alert(kind, c, old_price=old_price, min_year=cfg.filters.min_year))
    out.alerts.sort(key=lambda a: a.sort_key)

    if seeding:
        store.mark_seeded(src.name)
        out.seeded = len(listings)
    store.finish_run(run_id, now(), fetched=out.fetched, new=out.new, legacy_dropped=out.legacy_dropped)
    return out


class Notifier:
    """Sends alerts and error messages. With tg=None (dry-run) it prints instead and marks nothing."""

    def __init__(self, store: Store, cfg: Config, tg: TelegramClient | None, chat_id: str | None,
                 error_chat_id: str | None = None, *, printer: Callable[[str], None] = print,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.store = store
        self.cfg = cfg
        self.tg = tg
        self.chat_id = chat_id
        self.error_chat_id = error_chat_id or chat_id
        self.printer = printer
        self.now = now

    @property
    def live(self) -> bool:
        return self.tg is not None and bool(self.chat_id)

    def unknown_mode(self) -> str:
        return str(self.store.get_setting("unknown_year_mode", self.cfg.alerts.unknown_year_mode))

    async def send_text(self, html: str, chat_id: str | None = None) -> bool:
        if not self.live:
            self.printer(html)
            return True
        try:
            await self.tg.send_message(chat_id or self.chat_id, html)  # type: ignore[union-attr]
            return True
        except TelegramError as e:
            log.error("telegram send failed: %s", e)
            return False

    async def deliver(self, outcome: RunOutcome) -> int:
        """Sends this run's alerts; returns how many went out."""
        sent = 0
        if outcome.seeded is not None:
            await self.send_text(f"<b>{esc(outcome.source)}</b>: seeded {outcome.seeded} listings "
                                 "(no alerts for the first run)")
        mode = self.unknown_mode()
        for a in outcome.alerts:
            x = a.listing
            if a.unknown_year and mode in ("digest", "off"):
                if mode == "digest":
                    self.store.queue_digest(x.source, x.listing_id, self.now())
                # Off or queued: never alerted instantly later, even if the mode changes.
                self.store.mark_notified(x.source, x.listing_id, a.kind, x.price_eur,
                                         a.text().split("\n", 1)[0], self.now(), log=False)
                continue
            if not self.live:
                self.printer(a.text() + "\n")
                continue
            try:
                await self.tg.send_alert(self.chat_id, a.html(), a.html(limit=4096), x.image_url)  # type: ignore[union-attr]
            except TelegramError as e:
                log.error("alert send failed for %s: %s", x.listing_id, e)
                continue  # stays pending, retried next run
            self.store.mark_notified(x.source, x.listing_id, a.kind, x.price_eur,
                                     " | ".join(a.text().split("\n")[:3]) + f" | {x.url}", self.now())
            sent += 1
        if outcome.run_id:
            self.store.add_alerted(outcome.run_id, sent)
        return sent

    async def flush_digest(self, force: bool = False) -> int:
        hours = float(self.store.get_setting("digest_hours", self.cfg.alerts.digest_hours))
        last = self.store.get_setting("digest_last_sent")
        now = self.now()
        if not force and last and now - datetime.fromisoformat(last) < timedelta(hours=hours):
            return 0
        rows = self.store.digest_items()
        if not rows:
            return 0
        lines = []
        for r in rows:
            price = "price on request" if r["price_eur"] is None else f"€ {r['price_eur']:.0f}"
            dist = f" {r['distance_km']:.0f} km" if r["distance_km"] is not None else ""
            lines.append(f"• {esc(r['type'] or '?')} · {esc(price)} · {esc(r['location'] or '')}{dist}\n"
                         f"  <a href=\"{esc(r['url'])}\">{esc(r['title'][:80])}</a>")
        header = f"<b>[?] Unknown-year digest: {len(rows)} listing{'s' if len(rows) != 1 else ''}</b>"
        msgs, cur = [], header
        for ln in lines:
            if len(cur) + len(ln) + 1 > 4000:
                msgs.append(cur)
                cur = header + " (cont.)"
            cur += "\n" + ln
        msgs.append(cur)
        for m in msgs:
            if not await self.send_text(m):
                return 0
        self.store.clear_digest()
        self.store.set_setting("digest_last_sent", now.isoformat())
        return len(rows)

    async def send_error(self, key: str, text: str, photo: bytes | None = None) -> bool:
        """At most one message per key per hour."""
        now = self.now()
        if not self.store.error_due(key, now):
            return False
        html = f"<b>[ERROR]</b> {esc(text)}"
        if not self.live:
            self.printer(html)
        else:
            try:
                if photo:
                    await self.tg.send_photo(self.error_chat_id, photo, html[:1024])  # type: ignore[union-attr]
                else:
                    await self.tg.send_message(self.error_chat_id, html)  # type: ignore[union-attr]
            except TelegramError as e:
                log.error("error alert failed: %s", e)
                return False
        self.store.error_sent(key, now)
        return True

