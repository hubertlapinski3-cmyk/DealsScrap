import asyncio
import copy
from datetime import datetime, timedelta, timezone

import pytest

from miele_monitor.config import load_config
from miele_monitor.models import PRICE_FIXED, Listing
from miele_monitor.monitor import Notifier
from miele_monitor.service import Service, heartbeat_text, next_heartbeat
from miele_monitor.sources.base import Source, SourceError
from miele_monitor.store import Store
from miele_monitor.year import ModelTable

T0 = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


def L(i, price=300.0, desc="gekocht in 2021"):
    return Listing(source="2ememain", listing_id=f"m{i}", url=f"https://www.2ememain.be/v/a/b/m{i}-x",
                   title="Miele W1 wasmachine", description=desc, price_eur=price, price_type=PRICE_FIXED,
                   location="Jette", distance_km=10.0, category_id=563)


class FakeSource(Source):
    name = "tweedehands"
    listing_source = "2ememain"

    def __init__(self, delay=0.0):
        self.batches = []
        self.default = [L(1)]
        self.delay = delay
        self.calls = 0
        self.closed = False
        self.last_primary_count = None

    async def fetch(self):
        self.calls += 1
        if self.delay:
            await asyncio.sleep(self.delay)
        b = self.batches.pop(0) if self.batches else self.default
        if isinstance(b, Exception):
            raise b
        self.last_primary_count = len(b)
        return [copy.deepcopy(x) for x in b]

    async def aclose(self):
        self.closed = True


class FakeTG:
    def __init__(self):
        self.sent = []
        self.updates = asyncio.Queue()
        self.offsets = []
        self.closed = False

    async def send_message(self, chat, html, disable_preview=False):
        self.sent.append(("msg", chat, html))

    async def send_alert(self, chat, caption, text, image):
        self.sent.append(("alert", chat, caption))

    async def send_photo(self, chat, photo, caption):
        self.sent.append(("photo", chat, caption))

    async def get_updates(self, offset=None, timeout_s=0):
        self.offsets.append(offset)
        return await self.updates.get()

    async def aclose(self):
        self.closed = True

    def texts(self):
        return [h for _, _, h in self.sent]


@pytest.fixture
def cfg(root):
    c = load_config(root / "tests" / "fixtures" / "config_miele.yaml")
    c.sources["tweedehands"].interval_min = 1
    c.sources["tweedehands"].jitter_sec = 0
    return c


def make(cfg, src=None, store=None, tg=None, clock=None):
    store = store or Store(":memory:")
    clock = clock or Clock()
    tg = tg or FakeTG()
    src = src or FakeSource()
    notifier = Notifier(store, cfg, tg, "42", now=clock)
    svc = Service(cfg, ModelTable(), store, notifier, {"tweedehands": src}, tg=tg, chat_id="42", now=clock)
    return svc, src, tg, store, clock


def upd(uid, text, chat=42):
    return {"update_id": uid, "message": {"chat": {"id": chat}, "text": text}}


# ------------------------------------------------------------------ scheduler


async def test_runs_never_overlap(cfg):
    svc, src, tg, store, clock = make(cfg, FakeSource(delay=0.05))
    await asyncio.gather(svc.run_once("tweedehands"), svc.run_once("tweedehands", manual=True),
                         svc.run_once("tweedehands", manual=True))
    assert src.calls == 3 and svc.max_parallel_runs["tweedehands"] == 1


async def test_source_loop_interval_and_runnow(cfg):
    svc, src, tg, store, clock = make(cfg)
    task = asyncio.create_task(svc.source_loop("tweedehands"))
    await asyncio.sleep(0.05)
    assert src.calls == 1  # first run immediately, next one in 60 s
    await svc.handle_update(upd(1, "/runnow"))
    await asyncio.sleep(0.05)
    assert src.calls == 2
    assert "running now: tweedehands" in tg.texts()
    svc.request_stop()
    await asyncio.wait_for(task, 1)


async def test_paused_by_command_skips_scheduled_runs(cfg):
    svc, src, tg, store, clock = make(cfg)
    await svc.handle_update(upd(1, "/pause"))
    assert await svc.run_once("tweedehands") is None and src.calls == 0
    await svc.handle_update(upd(2, "/resume tweedehands"))
    assert await svc.run_once("tweedehands") is not None


# ------------------------------------------------------------------ polling


async def test_offset_persisted_and_reused(cfg):
    store = Store(":memory:")
    svc, src, tg, store, clock = make(cfg, store=store)
    task = asyncio.create_task(svc.poll_loop())
    await tg.updates.put([upd(100, "/help"), upd(101, "/status")])
    await asyncio.sleep(0.05)
    assert store.get_setting("tg_offset") == 102
    assert len(tg.sent) == 2
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    # A restarted service resumes from the stored offset.
    svc2, _, tg2, _, _ = make(cfg, store=store)
    task2 = asyncio.create_task(svc2.poll_loop())
    await asyncio.sleep(0.02)
    assert tg2.offsets == [102]
    task2.cancel()
    await asyncio.gather(task2, return_exceptions=True)


async def test_offset_saved_before_handling(cfg):
    svc, src, tg, store, clock = make(cfg)

    def boom(chat, text):
        assert store.get_setting("tg_offset") == 8
        raise RuntimeError("handler crashed")

    svc.commands.handle = boom
    await tg.updates.put([upd(7, "/status")])
    task = asyncio.create_task(svc.poll_loop())
    await asyncio.sleep(0.05)
    assert not task.done()  # polling survives a crashing command
    assert store.get_setting("tg_offset") == 8  # and the command is not replayed after a restart
    assert tg.offsets == [None, 8]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_unauthorized_sender_ignored(cfg, caplog):
    import logging

    svc, src, tg, store, clock = make(cfg)
    with caplog.at_level(logging.DEBUG, logger="miele_monitor.commands"):
        await svc.handle_update(upd(1, "/pause all", chat=666))
    assert tg.sent == [] and not store.get_setting("paused:tweedehands")
    assert "ignored message from chat 666" in caplog.text
    await svc.handle_update({"update_id": 2, "message": {"chat": {"id": 42}, "photo": []}})
    assert tg.sent == []


# ------------------------------------------------------------------ commands through the service


async def test_radius_changes_server_side_query(cfg):
    from miele_monitor.main import build_sources

    store = Store(":memory:")
    sources = build_sources(cfg, store)
    tw = sources["tweedehands"]
    assert ("distanceMeters", "60000") in tw.search_params(with_category=True, offset=0)
    svc, _, tg, _, _ = make(cfg, store=store)
    await svc.handle_update(upd(1, "/radius 25"))
    assert ("distanceMeters", "25000") in tw.search_params(with_category=True, offset=0)
    assert "radius: 25 km around 1000" in tg.texts()[-1]
    await tw.aclose()


async def test_command_effects(cfg):
    svc, src, tg, store, clock = make(cfg)
    for i, (cmd, key, val) in enumerate([
        ("/maxprice fridge 1200", "max_price:fridge", 1200.0),
        ("/unknown digest", "unknown_year_mode", "digest"),
        ("/unknown off", "unknown_year_mode", "off"),
        ("/pause tweedehands", "paused:tweedehands", True),
    ]):
        await svc.handle_update(upd(i, cmd))
        assert store.get_setting(key) == val, cmd
    await svc.handle_update(upd(10, "/setyear WWD320 2019"))
    assert store.overrides() == {"WWD320": (2019, None)}
    await svc.handle_update(upd(11, "/delyear WWD320"))
    assert store.overrides() == {}
    await svc.handle_update(upd(12, "/test"))
    assert sum("[TEST]" in t for t in tg.texts()) == 2


async def test_rescan_command(cfg):
    svc, src, tg, store, clock = make(cfg)
    src.default = [L(i, price=1000) for i in range(3)]
    await svc.run_once("tweedehands")  # seeds; all above the 900 washer max
    store.set_setting("max_price:washer", 1500.0)
    await svc.handle_update(upd(1, "/rescan"))
    assert sum(k == "alert" for k, _, _ in tg.sent) == 3
    assert tg.texts()[-1] == "rescan: 3 stored listings now pass, 3 alerted"


# ------------------------------------------------------------------ health


async def test_pause_after_three_failures_resume_and_recover(cfg):
    svc, src, tg, store, clock = make(cfg)
    src.batches = [SourceError("HTTP 503"), SourceError("HTTP 503"), SourceError("HTTP 503")]
    for _ in range(3):
        await svc.run_once("tweedehands")
    errors = [t for t in tg.texts() if "[ERROR]" in t]
    assert len(errors) == 1 and "paused for 30 min" in errors[0]
    assert await svc.run_once("tweedehands") is None and src.calls == 3  # paused
    assert "paused after errors" in svc.commands.handle(42, "/status")
    clock.advance(minutes=31)  # automatic resume
    out = await svc.run_once("tweedehands")
    assert out is not None
    assert any("[OK]" in t and "working again" in t for t in tg.texts())


async def test_resume_command_clears_error_pause(cfg):
    svc, src, tg, store, clock = make(cfg)
    src.batches = [SourceError("x")] * 3
    for _ in range(3):
        await svc.run_once("tweedehands")
    assert svc.health["tweedehands"].is_paused()
    await svc.handle_update(upd(1, "/resume"))
    assert not svc.health["tweedehands"].is_paused()


async def test_zero_results_breakage_once(cfg):
    svc, src, tg, store, clock = make(cfg)
    src.default = []
    for _ in range(5):
        await svc.run_once("tweedehands")
    errors = [t for t in tg.texts() if "[ERROR]" in t]
    assert len(errors) == 1 and "zero results" in errors[0]


async def test_identical_errors_once_per_hour(cfg):
    svc, src, tg, store, clock = make(cfg)
    for _ in range(2):
        src.batches = [SourceError("HTTP 503")] * 3
        for _ in range(3):
            await svc.run_once("tweedehands", manual=True)
        clock.advance(minutes=5)
    assert len([t for t in tg.texts() if "[ERROR]" in t]) == 1


# ------------------------------------------------------------------ heartbeat


def test_next_heartbeat_brussels():
    # 09:00 in Brussels in December is 08:00 UTC
    assert next_heartbeat(datetime(2026, 12, 9, 7, 0, tzinfo=timezone.utc), "09:00", "Europe/Brussels") == \
        datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)
    assert next_heartbeat(datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc), "09:00", "Europe/Brussels") == \
        datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
    assert next_heartbeat(datetime(2026, 7, 1, 6, 0, tzinfo=timezone.utc), "09:00", "Europe/Brussels") == \
        datetime(2026, 7, 1, 7, 0, tzinfo=timezone.utc)


def test_heartbeat_content():
    store = Store(":memory:")
    rid = store.start_run("tweedehands", T0)
    store.finish_run(rid, T0, fetched=60, new=4, legacy_dropped=3,
                     drops={"category": 10, "keyword": 5, "price": 2, "too_old": 1, "other": 1})
    store.add_alerted(rid, 2, 1)
    store.set_setting("paused:facebook", True)
    text = heartbeat_text(store, ["tweedehands", "facebook"], {}, T0 + timedelta(hours=1))
    assert "fetched 60, new 4, alerted 2" in text
    assert "dropped: category 10, keyword 5, price 2, too_old 1, legacy 3, other 1" in text
    assert "failed sends 1" in text
    assert "paused: facebook (command)" in text
    assert "database:" in text


# ------------------------------------------------------------------ shutdown


async def test_graceful_shutdown(cfg):
    svc, src, tg, store, clock = make(cfg, FakeSource(delay=0.1))
    task = asyncio.create_task(svc.run())
    await asyncio.sleep(0.02)  # a run is in progress
    svc.request_stop()
    await asyncio.wait_for(task, 2)
    assert src.calls == 1 and src.closed and tg.closed
    with pytest.raises(Exception):
        store.db.execute("SELECT 1")  # store closed after the run finished


async def test_shutdown_lets_current_run_finish(cfg):
    store = Store(":memory:")
    svc, src, tg, _, clock = make(cfg, FakeSource(delay=0.1), store=store)
    rows = []
    orig_close = store.close

    def close_spy():
        rows.append(store.db.execute("SELECT finished_at FROM runs").fetchall())
        orig_close()

    store.close = close_spy
    task = asyncio.create_task(svc.run())
    await asyncio.sleep(0.02)
    svc.request_stop()
    await asyncio.wait_for(task, 2)
    assert rows and rows[0][0][0] is not None  # the run in progress was completed and recorded
