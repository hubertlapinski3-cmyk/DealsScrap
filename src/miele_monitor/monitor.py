"""One run of one source: fetch, evaluate, persist, decide alerts. And the Telegram side of alerts.

Alert rules (every alert re-runs the full evaluation on the current listing data first:
classification, exclusions, year status incl. legacy/too_old, min/max price, distance; the
unknown-year mode is applied when sending):
- NEW: a listing not in the database that passes. Never during the first run of a source
  (seeding stores everything silently) or with --seed-only.
- NEW "now within your price limit": a never-alerted listing that was dropped for its price and
  whose price went down so that it now passes.
- PRICE DROP: a known listing that passes and whose price fell by at least
  alerts.price_drop_min_pct against the last alerted price (or the first seen price if never
  alerted). The reference moves to the new price, so the same price never alerts twice.
- A decided alert stays pending until sent; failed sends retry with backoff across runs (10, 20,
  40, 80 min), at most 5 attempts. A Telegram 400 that is not about the photo or caption fails at
  once. Given-up alerts are logged and reported once.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from miele_monitor.alerts import KIND_DROP, KIND_NEW, Alert
from miele_monitor.config import Config
from miele_monitor.deals import Dealer
from miele_monitor.models import APPLIANCE_TYPES, Listing
from miele_monitor.notify import TelegramClient, TelegramError, esc
from miele_monitor.photos import PhotoReader
from miele_monitor.pipeline import Candidate, Overrides, apply_year, detail_priority, evaluate, is_legacy_drop, rate
from miele_monitor.sources.base import Source
from miele_monitor.store import Store
from miele_monitor.year import UNKNOWN, ModelKnowledge, ModelTable, Observation

log = logging.getLogger(__name__)

NOTE_WITHIN_LIMIT = "now within your price limit"
RESCAN_DAYS = 7
RESCAN_CAP = 20
DROP_BUCKETS = ("category", "keyword", "price", "too_old", "legacy", "other")


def load_overrides(store: Store) -> Overrides:
    mp = {t: float(v) for t in APPLIANCE_TYPES if (v := store.get_setting(f"max_price:{t}")) is not None}
    radius = store.get_setting("radius_km")
    unknown = store.get_setting("send_unknown_year")
    return Overrides(max_price_eur=mp or None, max_distance_km=float(radius) if radius is not None else None,
                     send_unknown_year=bool(unknown) if unknown is not None else None)


def knowledge(store: Store, table: ModelTable) -> ModelKnowledge:
    return ModelKnowledge(table, store.overrides(), store)


def drop_bucket(c: Candidate) -> str | None:
    if c.passes:
        return None
    if c.classification.path == "category-excluded":
        return "category"
    if not c.classification.accepted:
        return "keyword"
    d = c.dropped or ""
    if d.startswith("price"):
        return "price"
    if c.year is not None and c.year.legacy:
        return "legacy"
    if d.startswith("too old"):
        return "too_old"
    return "other"


def listing_from_row(r) -> Listing:  # noqa: ANN001 - sqlite3.Row
    posted = r["posted_approx"]
    return Listing(source=r["source"], listing_id=r["listing_id"], url=r["url"], title=r["title"],
                   description=r["description"] or "", price_eur=r["price_eur"], price_type=r["price_type"] or "unknown",
                   location=r["location"] or "", distance_km=r["distance_km"], image_url=r["image_url"],
                   category_id=r["category_id"], posted_at_approx=date.fromisoformat(posted) if posted else None,
                   photo_text=r["photo_text"],
                   photo_range=(r["photo_year_min"], r["photo_year_max"]) if r["photo_year_min"] else None)


def restore_photo_info(store: Store, x: Listing) -> bool:
    """What an earlier run read on the photo; False when the photo was never looked at."""
    checked, x.photo_text, lo, hi = store.photo_info(*x.key)
    x.photo_range = (lo, hi) if lo and hi else None
    return checked


@dataclass
class RunOutcome:
    source: str
    fetched: int = 0
    new: int = 0
    alerts: list[Alert] = field(default_factory=list)
    seeded: int | None = None
    legacy_dropped: int = 0
    evidence_added: int = 0
    drops: dict[str, int] = field(default_factory=dict)
    primary_count: int | None = None
    run_id: int = 0


async def run_source(src: Source, store: Store, cfg: Config, table: ModelTable, *,
                     now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                     seed_only: bool = False, dealer: Dealer | None = None,
                     photos: PhotoReader | None = None) -> RunOutcome:
    """Raises the source's error after recording it in the runs table."""
    t0 = now()
    run_id = store.start_run(src.name, t0)
    out = RunOutcome(src.name, run_id=run_id)
    try:
        listings = await src.fetch()
    except Exception as e:
        store.finish_run(run_id, now(), error=f"{type(e).__name__}: {e}"[:300])
        raise
    out.primary_count = getattr(src, "last_primary_count", None)
    today = t0.astimezone(ZoneInfo(cfg.timezone)).date()
    ov = load_overrides(store)
    know = knowledge(store, table)
    seeding = seed_only or not store.is_seeded(src.name)
    out.fetched = len(listings)

    new_keys = {x.key for x in listings if not store.exists(*x.key)}
    for x in listings:
        restore_photo_info(store, x)
    cands = [evaluate(x, cfg, know, today, ov) for x in listings]

    if not seeding:
        sc = cfg.sources.get(src.name)
        cap = int(sc.get("detail_fetch_cap", 10)) if sc else 10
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

    photo_results = await look_at_photos(src, store, cfg, cands, photos, know, today, ov, ts) if photos else {}
    if dealer:
        for c in cands:
            rate(c, dealer, ts, cfg.alerts.only_deals)

    out.legacy_dropped = sum(is_legacy_drop(c) for c in cands)
    for c in cands:
        b = drop_bucket(c)
        if b and b != "legacy":
            out.drops[b] = out.drops.get(b, 0) + 1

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
            price_type=x.price_type, location=x.location, distance_km=x.distance_km, now=ts,
            description=x.description, category_id=x.category_id, image_url=x.image_url,
            posted_approx=x.posted_at_approx.isoformat() if x.posted_at_approx else None, drop_reason=c.dropped,
            brand=c.classification.brand)
        if x.key in photo_results:
            store.set_photo_info(*x.key, x.photo_text, *(x.photo_range or (None, None)))
        out.new += is_new
        if seeding or not c.passes:
            continue
        if is_new:
            store.set_pending(*x.key, KIND_NEW)
            continue
        if prev is None or x.price_eur is None:
            continue
        was_price_drop = (prev.drop_reason or "").startswith("price")
        if (not prev.notified_at and was_price_drop and prev.last_price_eur is not None
                and x.price_eur < prev.last_price_eur):
            store.set_pending(*x.key, KIND_NEW, prev.last_price_eur, NOTE_WITHIN_LIMIT)
            continue
        ref = prev.reference_price
        if ref is not None and ref > 0 and x.price_eur <= ref * (1 - drop_pct / 100.0):
            store.set_pending(*x.key, KIND_DROP, ref)

    # Pending alerts that are due: this run's decisions plus earlier unsent ones.
    # Each is evaluated again on current data; one that no longer passes is cancelled.
    out.alerts = pending_alerts(store, cfg, src.listing_source_name, by_key, know, today, ov, now(), dealer)

    if seeding:
        if not store.is_seeded(src.name):
            store.mark_seeded(src.name)
        out.seeded = len(listings)
    store.finish_run(run_id, now(), fetched=out.fetched, new=out.new, legacy_dropped=out.legacy_dropped,
                     drops=out.drops)
    return out


async def look_at_photos(src: Source, store: Store, cfg: Config, cands: list[Candidate], photos: PhotoReader,
                         know: ModelKnowledge, today: date, ov: Overrides, now: datetime) -> dict[tuple[str, str], bool]:
    """At most photos.per_run_cap downloads per run: first accepted listings without a known year, then
    listings with a known year whose photo can serve as a reference."""
    ok = [c for c in cands if c.classification.accepted and c.year and c.listing.image_url
          and (c.dropped is None or c.dropped.startswith("price"))]
    unknown = [c for c in ok if not c.year.range_known and not store.photo_info(*c.listing.key)[0]]
    known = [c for c in ok if c.year.range_min and c.year.range_max and not c.year.range_from_photo
             and not store.has_photo_ref(*c.listing.key)]
    done: dict[tuple[str, str], bool] = {}
    for c in (unknown + known)[:cfg.photos.per_run_cap]:
        x, cl = c.listing, c.classification
        try:
            image = await src.fetch_image(x.image_url or "")
            if image is None:
                continue
            if c.year.range_known:
                photos.learn(image, x.key, cl.brand or "", cl.type or "", (c.year.range_min, c.year.range_max), now)
                continue
            x.photo_text = photos.read_text(image)
            apply_year(c, cfg, know, today, ov)
            if not c.year.range_known:
                x.photo_range = photos.compare(image, cl.brand or "", cl.type or "")
                apply_year(c, cfg, know, today, ov)
            done[x.key] = True
        except Exception as e:  # noqa: BLE001 - a bad photo must not stop the run
            log.info("photo of %s not read: %s", x.listing_id, e)
    return done


def pending_alerts(store: Store, cfg: Config, listing_source: str, by_key: dict[tuple[str, str], Candidate],
                   know: ModelKnowledge, today: date, ov: Overrides, now: datetime,
                   dealer: Dealer | None = None) -> list[Alert]:
    alerts = []
    for r in store.pending(listing_source, now):
        key = (r["source"], r["listing_id"])
        c = by_key.get(key)
        if c is None:
            c = evaluate(listing_from_row(r), cfg, know, today, ov)
            if dealer:
                rate(c, dealer, now, cfg.alerts.only_deals)
        if not c.passes:
            store.set_pending(*key, None)
            continue
        alerts.append(Alert(r["alert_pending"], c, old_price=r["alert_old_price_eur"],
                            min_year=cfg.filters.min_year, note=r["alert_note"]))
    alerts.sort(key=lambda a: a.candidate.deal.sort_key if a.candidate.deal else (a.sort_key, 0.0))
    return alerts


def rescan(store: Store, cfg: Config, table: ModelTable, now: datetime, cap: int = RESCAN_CAP,
           dealer: Dealer | None = None) -> tuple[list[Alert], int]:
    """Stored listings seen in the last 7 days that were never alerted and pass the current filters.
    Returns the first `cap` alerts (marked pending) and the total number that would pass."""
    today = now.astimezone(ZoneInfo(cfg.timezone)).date()
    ov = load_overrides(store)
    know = knowledge(store, table)
    passing = []
    for r in store.recent_unalerted(now - timedelta(days=RESCAN_DAYS)):
        c = evaluate(listing_from_row(r), cfg, know, today, ov)
        if dealer:
            rate(c, dealer, now, cfg.alerts.only_deals)
        if c.passes:
            passing.append(Alert(KIND_NEW, c, min_year=cfg.filters.min_year, note="rescan"))
    passing.sort(key=lambda a: a.sort_key)
    chosen = passing[:cap]
    for a in chosen:
        store.set_pending(*a.listing.key, KIND_NEW, None, "rescan")
    return chosen, len(passing)


_MEDIA_400 = re.compile(r"caption|photo|image|file|url content|media|wrong type", re.I)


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

    async def deliver_alerts(self, alerts: list[Alert], run_id: int = 0) -> int:
        """Sends alerts; returns how many went out."""
        sent = failed = 0
        given_up: list[tuple[Alert, str]] = []
        mode = self.unknown_mode()
        for a in alerts:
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
                failed += 1
                permanent = e.error_code == 400 and not _MEDIA_400.search(str(e))
                if self.store.send_failed(x.source, x.listing_id, self.now(), permanent):
                    log.error("alert for %s given up: %s", x.listing_id, e)
                    given_up.append((a, str(e)))
                else:
                    log.warning("alert for %s failed, will retry: %s", x.listing_id, e)
                continue
            self.store.mark_notified(x.source, x.listing_id, a.kind, x.price_eur,
                                     " | ".join(a.text().split("\n")[:3]) + f" | {x.url}", self.now())
            sent += 1
        if run_id:
            self.store.add_alerted(run_id, sent, failed)
        for a, err in given_up:
            await self.send_error(f"alert_failed:{a.listing.source}:{a.listing.listing_id}",
                                  f"alert for {a.listing.title[:80]} ({a.listing.url}) failed and was dropped: {err}")
        return sent

    async def deliver(self, outcome: RunOutcome) -> int:
        if outcome.seeded is not None:
            await self.send_text(f"<b>{esc(outcome.source)}</b>: seeded {outcome.seeded} listings "
                                 "(no alerts for the first run)")
        cap = self.cfg.alerts.max_per_run
        now, rest = (outcome.alerts[:cap], outcome.alerts[cap:]) if cap else (outcome.alerts, [])
        sent = await self.deliver_alerts(now, outcome.run_id)
        if rest and self.live:
            for a in rest:  # shown by /deals, never sent one by one later
                x = a.listing
                self.store.mark_notified(x.source, x.listing_id, a.kind, x.price_eur, "", self.now(), log=False)
            many = "s" if len(rest) > 1 else ""
            await self.send_text(f"{len(rest)} autre{many} bon{many} deal{many} : /deals")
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
