"""The long-running process: one asyncio loop with

- a scheduler task per enabled source (interval + random jitter, never overlapping with itself),
- Telegram long polling (getUpdates, timeout 50 s) with the offset persisted before each update is
  handled, so a command is never processed twice after a restart,
- a heartbeat at alerts.heartbeat_time (config timezone), a digest flusher and a daily prune.

Errors: SourceHealth pauses a source for 30 minutes after 3 consecutive failures (one error alert),
resumes automatically, and reports recovery. Three empty category queries in a row give one
probable-breakage alert. Identical error texts go out at most once per hour (Notifier.send_error).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import signal
from datetime import datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from miele_monitor.commands import CommandHandler, SourceStatus
from miele_monitor.config import Config
from miele_monitor.deals import Dealer
from miele_monitor.monitor import Notifier, RunOutcome, rescan, run_source
from miele_monitor.notify import TelegramClient, TelegramError, esc
from miele_monitor.phone import PhoneAssistant
from miele_monitor.photos import PhotoReader
from miele_monitor.sources.base import HealthEvent, Source, SourceHealth
from miele_monitor.store import Store
from miele_monitor.year import ModelTable

log = logging.getLogger(__name__)

POLL_TIMEOUT_S = 50
DIGEST_CHECK_S = 300
PRUNE_EVERY = timedelta(days=1)


def next_heartbeat(now: datetime, hhmm: str, tz: str) -> datetime:
    h, m = (int(x) for x in hhmm.split(":"))
    local = now.astimezone(ZoneInfo(tz))
    target = local.replace(hour=h, minute=m, second=0, microsecond=0)
    if target <= local:
        target += timedelta(days=1)
    return target.astimezone(timezone.utc)


def heartbeat_text(store: Store, sources: list[str], health: dict[str, SourceHealth], now: datetime) -> str:
    since = now - timedelta(hours=24)
    lines = ["<b>Daily heartbeat</b> (last 24 h)"]
    paused = []
    for s in sources:
        t = store.run_totals(s, since)
        lines.append(
            f"\n<b>{esc(s)}</b>: {t['runs']} runs, fetched {t['fetched']}, new {t['new']}, alerted {t['alerted']}\n"
            f"dropped: category {t['drop_category']}, keyword {t['drop_keyword']}, price {t['drop_price']}, "
            f"too_old {t['drop_too_old']}, legacy {t['legacy']}, other {t['drop_other']}\n"
            f"errors {t['errors']}, failed sends {t['failed_sends']}")
        if store.get_setting(f"paused:{s}", False):
            paused.append(f"{s} (command)")
        elif s in health and health[s].is_paused():
            paused.append(f"{s} (errors)")
    lines.append(f"\npaused: {esc(', '.join(paused)) if paused else 'none'}")
    lines.append(f"database: {store.db_size_bytes() / 1_048_576:.1f} MB, {store.count_listings()} listings")
    return "\n".join(lines)


class Service:
    def __init__(self, cfg: Config, table: ModelTable, store: Store, notifier: Notifier,
                 sources: dict[str, Source], *, tg: TelegramClient | None = None, chat_id: str | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 rng: random.Random | None = None, dealer: Dealer | None = None,
                 photos: PhotoReader | None = None, phone: PhoneAssistant | None = None) -> None:
        self.cfg = cfg
        self.dealer = dealer
        self.photos = photos
        self.phone = phone
        self.table = table
        self.store = store
        self.notifier = notifier
        self.sources = sources
        self.tg = tg
        self.now = now
        self.rng = rng or random.Random()
        self.stop_event = asyncio.Event()
        self.locks = {n: asyncio.Lock() for n in sources}
        self.wake = {n: asyncio.Event() for n in sources}
        self.next_run: dict[str, datetime] = {}
        self.health = {n: SourceHealth(n, clock=lambda: self.now().timestamp()) for n in sources}
        self.commands = CommandHandler(store, cfg, table, chat_id, sources=list(sources),
                                       live_status=self.live_status, now=now)
        self.tasks: list[asyncio.Task[None]] = []
        self.max_parallel_runs: dict[str, int] = {n: 0 for n in sources}
        self._running: dict[str, int] = {n: 0 for n in sources}

    # ------------------------------------------------------------ status

    def live_status(self, name: str) -> SourceStatus:
        h = self.health.get(name)
        paused_until = datetime.fromtimestamp(h.paused_until, timezone.utc) if h and h.is_paused() else None
        return SourceStatus(paused_until, h.last_error if h else None, self.next_run.get(name))

    # ------------------------------------------------------------ one run

    async def run_once(self, name: str, *, manual: bool = False, seed_only: bool = False) -> RunOutcome | None:
        if not manual and self.store.get_setting(f"paused:{name}", False):
            return None
        h = self.health[name]
        if h.is_paused() and not manual:
            return None
        async with self.locks[name]:  # a source never runs in parallel with itself
            self._running[name] += 1
            self.max_parallel_runs[name] = max(self.max_parallel_runs[name], self._running[name])
            try:
                return await self._run_locked(name, seed_only)
            finally:
                self._running[name] -= 1

    async def _run_locked(self, name: str, seed_only: bool) -> RunOutcome | None:
        h = self.health[name]
        try:
            out = await run_source(self.sources[name], self.store, self.cfg, self.table, now=self.now,
                                   seed_only=seed_only, dealer=self.dealer, photos=self.photos)
        except Exception as e:  # noqa: BLE001 - any source failure is contained here
            log.warning("%s run failed: %s", name, e)
            await self._health_event(h.record_failure(f"{type(e).__name__}: {e}"))
            return None
        primary = out.primary_count if out.primary_count is not None else out.fetched
        await self._health_event(h.record_success(primary))
        if seed_only:
            return out
        await self.notifier.deliver(out)
        if out.seeded and self.phone:  # the first search alerts nothing, so show its best finds at once
            await self.notifier.send_text(self.phone.deals([]))
        return out

    async def _health_event(self, ev: HealthEvent | None) -> None:
        if ev is None:
            return
        if ev.kind == "recovered":
            await self.notifier.send_text(f"<b>[OK]</b> {esc(ev.source)}: {esc(ev.message)}")
        else:
            digest = hashlib.sha1(ev.message.encode()).hexdigest()[:10]
            await self.notifier.send_error(f"{ev.source}:{ev.kind}:{digest}", f"{ev.source}: {ev.message}")

    # ------------------------------------------------------------ loops

    async def _sleep(self, seconds: float, wake: asyncio.Event | None = None) -> None:
        waiters = [asyncio.create_task(self.stop_event.wait())]
        if wake is not None:
            waiters.append(asyncio.create_task(wake.wait()))
        try:
            await asyncio.wait(waiters, timeout=max(0.0, seconds), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                w.cancel()
        if wake is not None:
            wake.clear()

    async def source_loop(self, name: str) -> None:
        sc = self.cfg.sources[name]
        while not self.stop_event.is_set():
            manual = self.store.get_setting(f"runnow:{name}", False)
            if manual:
                self.store.del_setting(f"runnow:{name}")
            await self.run_once(name, manual=bool(manual))
            delay = sc.interval_min * 60 + self.rng.uniform(0, sc.jitter_sec)
            self.next_run[name] = self.now() + timedelta(seconds=delay)
            await self._sleep(delay, self.wake[name])

    async def poll_loop(self) -> None:
        if self.tg is None:
            return
        offset = self.store.get_setting("tg_offset")
        while not self.stop_event.is_set():
            try:
                updates = await self.tg.get_updates(offset, timeout_s=POLL_TIMEOUT_S)
            except TelegramError as e:
                log.warning("getUpdates failed: %s", e)
                await self._sleep(10)
                continue
            for u in updates:
                if not isinstance(u, dict) or not isinstance(u.get("update_id"), int):
                    continue
                offset = u["update_id"] + 1
                self.store.set_setting("tg_offset", offset)  # before handling: never processed twice
                try:
                    await self.handle_update(u)
                except Exception:  # noqa: BLE001 - one bad command must not stop polling
                    log.exception("command handling failed")

    async def handle_update(self, u: dict) -> None:
        msg = u.get("message") or {}
        chat = (msg.get("chat") or {}).get("id")
        text = msg.get("text")
        if self.phone and self.tg and self.commands.chat_id and str(chat) == self.commands.chat_id:
            answer = await self.phone.handle(self.tg, msg)
            if answer is not None:
                await self.notifier.send_text(answer)
                return
        if not isinstance(text, str):
            return
        reply = self.commands.handle(chat, text)
        if reply is None:
            return
        await self.notifier.send_text(reply)
        for action, args in self.commands.pop_actions():
            await self.run_action(action, args)

    async def run_action(self, action: str, args: list[str]) -> None:
        if action == "runnow":
            for n in args:
                if n in self.wake:
                    self.store.set_setting(f"runnow:{n}", True)
                    self.wake[n].set()
                else:
                    await self.notifier.send_text(f"{esc(n)} is not enabled")
        elif action == "resume":
            for n in args:
                if n in self.health:
                    self.health[n].clear_pause()
        elif action == "rescan":
            alerts, total = rescan(self.store, self.cfg, self.table, self.now(), dealer=self.dealer)
            sent = await self.notifier.deliver_alerts(alerts)
            rest = total - len(alerts)
            await self.notifier.send_text(
                f"rescan: {total} stored listing{'s' if total != 1 else ''} now pass, {sent} alerted"
                + (f", {rest} more not sent (cap {len(alerts)}); run /rescan again for the next batch" if rest > 0 else ""))
        elif action == "test":
            for a in sample_alerts():
                await self.notifier.send_text(a.html())

    async def heartbeat_loop(self) -> None:
        while not self.stop_event.is_set():
            target = next_heartbeat(self.now(), self.cfg.alerts.heartbeat_time, self.cfg.timezone)
            await self._sleep((target - self.now()).total_seconds())
            if self.stop_event.is_set():
                return
            await self.notifier.send_text(heartbeat_text(self.store, list(self.sources), self.health, self.now()))

    async def housekeeping_loop(self) -> None:
        last_prune: datetime | None = None
        while not self.stop_event.is_set():
            await self.notifier.flush_digest()
            if last_prune is None or self.now() - last_prune >= PRUNE_EVERY:
                n = self.store.prune(self.now())
                last_prune = self.now()
                if n:
                    log.info("pruned %d inactive listings", n)
            await self._sleep(DIGEST_CHECK_S)

    # ------------------------------------------------------------ lifecycle

    def request_stop(self) -> None:
        log.info("stopping")
        self.stop_event.set()

    def install_signal_handlers(self) -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, self.request_stop)
            except (NotImplementedError, RuntimeError):  # pragma: no cover - non-Unix
                pass

    async def run(self) -> None:
        self.tasks = [asyncio.create_task(self.source_loop(n), name=f"source:{n}") for n in self.sources]
        self.tasks += [asyncio.create_task(self.heartbeat_loop(), name="heartbeat"),
                       asyncio.create_task(self.housekeeping_loop(), name="housekeeping")]
        poll = asyncio.create_task(self.poll_loop(), name="poll") if self.tg else None
        await self.stop_event.wait()
        await self.shutdown(poll)

    async def shutdown(self, poll: asyncio.Task[None] | None = None, timeout: float = 30.0) -> None:
        """Stop polling at once; let a source finish its current run (and DB writes); close clients."""
        if poll is not None:
            poll.cancel()
            await asyncio.gather(poll, return_exceptions=True)
        done, pending = await asyncio.wait(self.tasks, timeout=timeout) if self.tasks else (set(), set())
        for t in pending:
            t.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for src in self.sources.values():
            try:
                await src.aclose()
            except Exception:  # noqa: BLE001
                pass
        if self.tg is not None:
            await self.tg.aclose()
        self.store.close()
        log.info("stopped")


def sample_alerts():  # noqa: ANN201
    from miele_monitor.alerts import KIND_NEW, Alert
    from miele_monitor.classify import Classification
    from miele_monitor.models import PRICE_BID_FROM, PRICE_FIXED, Listing
    from miele_monitor.pipeline import Candidate
    from miele_monitor.year import LIKELY, UNKNOWN, YearResult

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
