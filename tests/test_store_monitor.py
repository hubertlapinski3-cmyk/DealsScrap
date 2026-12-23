import copy
from datetime import datetime, timedelta, timezone

import pytest

from miele_monitor.alerts import KIND_DROP, KIND_NEW
from miele_monitor.commands import CommandHandler
from miele_monitor.config import load_config
from miele_monitor.models import PRICE_FIXED, Listing
from miele_monitor.monitor import Notifier, load_overrides, run_source
from miele_monitor.notify import TelegramError
from miele_monitor.sources.base import Source, SourceError
from miele_monitor.store import MIGRATIONS, Store
from miele_monitor.year import ModelTable, Observation

T0 = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)


def L(i, price=300.0, title="Miele W1 wasmachine", desc="gekocht in 2021", cat=563, dist=10.0):
    return Listing(source="2ememain", listing_id=f"m{i}", url=f"https://www.2ememain.be/v/a/b/m{i}-x", title=title,
                   description=desc, price_eur=price, price_type=PRICE_FIXED, location="Jette", distance_km=dist,
                   category_id=cat, image_url="https://img/x.jpg")


class FakeSource(Source):
    name = "2ememain"

    def __init__(self):
        self.batches = []
        self.enriched = []

    async def fetch(self):
        b = self.batches.pop(0)
        if isinstance(b, Exception):
            raise b
        return [copy.deepcopy(x) for x in b]

    async def enrich(self, listing):
        self.enriched.append(listing.listing_id)
        return False


class FakeTG:
    def __init__(self, fail=0, error=None):
        self.sent = []
        self.fail = fail
        self.error = error or TelegramError("boom", 500)
        self.attempts = 0

    async def send_alert(self, chat, caption, text, image):
        self.attempts += 1
        if self.fail:
            self.fail -= 1
            raise self.error
        self.sent.append(("alert", caption))

    async def send_message(self, chat, html):
        self.sent.append(("msg", html))

    async def send_photo(self, chat, photo, caption):
        self.sent.append(("photo", caption))


@pytest.fixture
def cfg(root):
    c = load_config(root / "tests" / "fixtures" / "config_miele.yaml")
    c.sources["2ememain"] = c.sources["tweedehands"]
    return c


@pytest.fixture
def env(cfg):
    store = Store(":memory:")
    clock = Clock()
    src = FakeSource()
    tg = FakeTG()
    notifier = Notifier(store, cfg, tg, "42", now=clock)
    return store, clock, src, tg, notifier


async def cycle(env, cfg, batch):
    store, clock, src, tg, notifier = env
    src.batches.append(batch)
    out = await run_source(src, store, cfg, ModelTable(), now=clock)
    await notifier.deliver(out)
    clock.advance(minutes=10)
    return out


# ------------------------------------------------------------------ store basics


def test_schema_and_wal(tmp_path):
    s = Store(tmp_path / "m.db")
    assert s.schema_version() == len(MIGRATIONS)
    assert s.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    s.close()
    s2 = Store(tmp_path / "m.db")  # reopen: no re-migration
    assert s2.schema_version() == len(MIGRATIONS)


def test_no_seller_columns():
    s = Store(":memory:")
    cols = {r[1] for r in s.db.execute("PRAGMA table_info(listings)")}
    assert not any("seller" in c or "phone" in c or "profile" in c for c in cols)


def test_settings_roundtrip():
    s = Store(":memory:")
    s.set_setting("max_price:washer", 500.0)
    s.set_setting("radius_km", 30)
    s.set_setting("send_unknown_year", False)
    ov = load_overrides(s)
    assert ov.max_price_eur == {"washer": 500.0} and ov.max_distance_km == 30 and ov.send_unknown_year is False


# ------------------------------------------------------------------ seeding, dedup, drops


async def test_first_run_seeds_silently(env, cfg):
    store, clock, src, tg, notifier = env
    out = await cycle(env, cfg, [L(1), L(2), L(3)])
    assert out.seeded == 3 and out.alerts == []
    assert tg.sent == [("msg", "<b>2ememain</b>: seeded 3 listings (no alerts for the first run)")]
    assert src.enriched == []  # no detail fetches while seeding
    assert store.count_listings() == 3


async def test_new_listing_alerts_once(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(1)])
    tg.sent.clear()
    out = await cycle(env, cfg, [L(1), L(2)])
    assert [a.kind for a in out.alerts] == [KIND_NEW] and out.alerts[0].listing.listing_id == "m2"
    assert len(tg.sent) == 1
    out = await cycle(env, cfg, [L(1), L(2)])
    assert out.alerts == [] and len(tg.sent) == 1
    assert store.last_run("2ememain")["alerted"] == 0


async def test_price_drop_threshold_and_no_repeat(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(1)])
    await cycle(env, cfg, [L(1), L(2, price=400)])  # NEW at 400
    tg.sent.clear()
    out = await cycle(env, cfg, [L(2, price=370)])  # -7.5%: no alert
    assert out.alerts == []
    out = await cycle(env, cfg, [L(2, price=360)])  # -10% vs alerted 400
    assert [a.kind for a in out.alerts] == [KIND_DROP] and out.alerts[0].old_price == 400
    assert "(was € 400)" in tg.sent[-1][1]
    out = await cycle(env, cfg, [L(2, price=360)])  # same price again: nothing
    assert out.alerts == []
    out = await cycle(env, cfg, [L(2, price=340)])  # -5.6% vs 360: nothing
    assert out.alerts == []
    out = await cycle(env, cfg, [L(2, price=320)])  # -11% vs 360
    assert [a.kind for a in out.alerts] == [KIND_DROP]
    hist = [r[0] for r in store.db.execute("SELECT price_eur FROM price_history WHERE listing_id='m2'")]
    assert hist == [400, 370, 360, 340, 320]


async def test_seeded_listing_drop_uses_first_price(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(1, price=500)])
    out = await cycle(env, cfg, [L(1, price=440)])
    assert [a.kind for a in out.alerts] == [KIND_DROP] and out.alerts[0].old_price == 500


async def test_filtered_listing_alerts_only_on_drop(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(9)])
    out = await cycle(env, cfg, [L(9), L(1, price=1000)])  # over the 900 washer max
    assert out.alerts == []
    store.set_setting("max_price:washer", 1200.0)  # raising the cap does not flood old listings
    out = await cycle(env, cfg, [L(9), L(1, price=1000)])
    assert out.alerts == []
    out = await cycle(env, cfg, [L(9), L(1, price=850)])  # already passing after the cap change: a plain drop
    assert [(a.kind, a.note, a.old_price) for a in out.alerts] == [(KIND_DROP, None, 1000)]


async def test_failed_send_retried_next_run(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(1)])
    tg.fail = 1
    out = await cycle(env, cfg, [L(1), L(2)])
    assert len(out.alerts) == 1 and tg.sent[-1][0] == "msg"  # only the seeding message so far
    out = await cycle(env, cfg, [L(1), L(2)])
    assert [a.listing.listing_id for a in out.alerts] == ["m2"] and tg.sent[-1][0] == "alert"
    out = await cycle(env, cfg, [L(1), L(2)])
    assert out.alerts == []


async def test_excluded_and_legacy_never_alert(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(1)])
    out = await cycle(env, cfg, [L(2, title="Miele stofzuiger", cat=556), L(3, title="Miele Novotronic droogkast",
                                                                           desc="", cat=562)])
    assert out.alerts == [] and out.legacy_dropped == 1
    assert store.last_run("2ememain")["legacy_dropped"] == 1


async def test_known_years_sorted_first_and_unknown_marked(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(1)])
    out = await cycle(env, cfg, [L(2, desc="mooi toestel"), L(3, desc="bouwjaar 2022")])
    assert [a.listing.listing_id for a in out.alerts] == ["m3", "m2"]
    assert tg.sent[-1][1].startswith("<b>[?] [NEW]")


async def test_digest_mode(env, cfg):
    store, clock, src, tg, notifier = env
    store.set_setting("unknown_year_mode", "digest")
    await cycle(env, cfg, [L(1)])
    tg.sent.clear()
    await cycle(env, cfg, [L(1), L(2, desc="mooi"), L(3, desc="bouwjaar 2022")])
    assert [k for k, _ in tg.sent] == ["alert"]  # only the known-year one instantly
    assert await notifier.flush_digest() == 1
    assert "Unknown-year digest: 1 listing" in tg.sent[-1][1]
    assert await notifier.flush_digest() == 0
    await cycle(env, cfg, [L(4, desc="mooi")])
    assert await notifier.flush_digest() == 0  # within digest_hours
    clock.advance(hours=3)
    assert await notifier.flush_digest() == 1


async def test_detail_fetch_only_for_new_unknown(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(1, desc="")])
    await cycle(env, cfg, [L(1, desc=""), L(2, desc=""), L(3, desc="bouwjaar 2021")])
    assert src.enriched == ["m2"]


async def test_source_error_recorded(env, cfg):
    store, clock, src, tg, notifier = env
    src.batches.append(SourceError("HTTP 403"))
    with pytest.raises(SourceError):
        await run_source(src, store, cfg, ModelTable(), now=clock)
    assert "403" in store.last_run("2ememain")["error"]


async def test_evidence_mined_and_used(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(9)])
    out = await cycle(env, cfg, [L(1, title="Miele WWD 320", desc="bouwjaar 2020"),
                                 L(2, title="Miele WWD 320", desc="3 jaar oud"),
                                 L(3, title="Miele WWD 320 WPS", desc="mooi")])
    assert out.evidence_added == 2
    third = next(a for a in out.alerts if a.listing.listing_id == "m3")
    assert third.candidate.year.reason == "seen as built 2020 in 2 listings"


def test_prune(env):
    store = env[0]
    store.upsert_listing(source="s", listing_id="old", url="u", title="t", type_="washer", model_code=None,
                         year_status=None, year_value=None, year_reason=None, price_eur=1.0, price_type="fixed",
                         location="", distance_km=None, now=T0 - timedelta(days=200))
    store.upsert_listing(source="s", listing_id="new", url="u", title="t", type_="washer", model_code=None,
                         year_status=None, year_value=None, year_reason=None, price_eur=1.0, price_type="fixed",
                         location="", distance_km=None, now=T0)
    assert store.prune(T0) == 1
    assert store.exists("s", "new") and not store.exists("s", "old")


async def test_error_dedup(env):
    store, clock, src, tg, notifier = env
    assert await notifier.send_error("2ememain:paused", "paused")
    assert not await notifier.send_error("2ememain:paused", "paused")
    clock.advance(minutes=61)
    assert await notifier.send_error("2ememain:paused", "paused")
    assert [k for k, _ in tg.sent] == ["msg", "msg"]


async def test_dry_notifier_prints(cfg):
    store = Store(":memory:")
    printed = []
    n = Notifier(store, cfg, None, None, printer=printed.append)
    assert await n.send_text("hi") and printed == ["hi"]


# ------------------------------------------------------------------ commands


@pytest.fixture
def cmds(cfg):
    store = Store(":memory:")
    clock = Clock()
    return store, CommandHandler(store, cfg, ModelTable(), "42", sources=["2ememain", "facebook"], now=clock)


def test_commands_auth(cmds):
    store, h = cmds
    assert h.handle(7, "/status") is None
    assert h.handle("42", "hello") is None
    assert "Unknown command" in h.handle(42, "/nope")


def test_pause_resume(cmds):
    store, h = cmds
    assert h.handle(42, "/pause facebook") == "paused: facebook. Now: 2ememain active, facebook paused"
    assert h.is_paused("facebook") and not h.is_paused("2ememain")
    assert h.handle(42, "/resume all") == "resumed: 2ememain, facebook. Now: 2ememain active, facebook active"
    assert h.pop_actions() == [("resume", ["2ememain", "facebook"])]
    assert not h.is_paused("facebook")
    assert "unknown source" in h.handle(42, "/pause ebay")


def test_runtime_settings(cmds):
    store, h = cmds
    assert h.handle(42, "/maxprice dryer 650") == "max price for dryer: €650 (config: €900)"
    assert "usage" in h.handle(42, "/maxprice toaster 1")
    assert h.handle(42, "/radius 35").startswith("radius: 35 km")
    assert h.handle(42, "/unknown off") == "unknown-year alerts: off"
    assert h.handle(42, "/unknown digest") == "unknown-year alerts: digest, every 3 h"
    assert store.get_setting("unknown_year_mode") == "digest"
    ov = load_overrides(store)
    assert ov.max_price_eur == {"dryer": 650.0} and ov.max_distance_km == 35
    assert "max dryer €650" in h.handle(42, "/status")


def test_setyear_delyear_models(cmds):
    store, h = cmds
    for i, code in enumerate(["WWD320", "WWD320", "TCF620", "W3241"]):
        store.upsert_listing(source="s", listing_id=str(i), url="u", title="t", type_="washer", model_code=code,
                             year_status="unknown", year_value=None,
                             year_reason="legacy generation (pre-W1/T1)" if code == "W3241" else "",
                             price_eur=1.0, price_type="fixed", location="", distance_km=None, now=T0)
    assert h.handle(42, "/models").splitlines()[1:3] == ["WWD320 × 2", "TCF620 × 1"]
    assert "W3241" not in h.handle(42, "/models")
    assert h.handle(42, "/setyear wwd-320 2019 - W1 2019 generation") == \
        "WWD320: built 2019- (manual, overrides models.yaml)"
    assert store.overrides() == {"WWD320": (2019, None)}
    assert "WWD320" not in h.handle(42, "/models")
    assert "usage" in h.handle(42, "/setyear WWD320")
    assert "before" in h.handle(42, "/setyear TCF620 2020 2018")
    assert h.handle(42, "/delyear WWD320") == "removed WWD320"
    assert h.handle(42, "/delyear WWD320") == "no override for WWD320"


def test_status_and_last(cmds):
    store, h = cmds
    rid = store.start_run("2ememain", T0)
    store.finish_run(rid, T0, fetched=60, new=3, alerted=2, legacy_dropped=4)
    store.mark_notified("2ememain", "m1", "NEW", 300.0, "[NEW] 2ememain | Washer | € 300 | https://x", T0)
    st = h.handle(42, "/status")
    assert "fetched 60, new 3, alerted 2, legacy dropped 4" in st and "4 legacy dropped" in st
    assert "[NEW] 2ememain | Washer" in h.handle(42, "/last 3")
    assert h.handle(42, "/test") and h.pop_actions() == [("test", [])]


def test_evidence_store_interface():
    s = Store(":memory:")
    o = Observation("WWD320", 2020, "built", "2ememain", "m1")
    assert s.add_evidence(o, T0) and not s.add_evidence(o, T0)
    assert s.observations("WWD320") == [o] and s.evidence_count() == 1


async def test_real_source_end_to_end_with_fixtures(cfg, root):
    """TweedehandsSource over saved responses: seed, then a new listing in the next run alerts."""
    import json

    import httpx

    from miele_monitor.dryrun import fixture_transport
    from miele_monitor.sources.tweedehands import TweedehandsSource

    fixtures = root / "tests" / "fixtures"
    store = Store(":memory:")
    clock = Clock()
    tg = FakeTG()
    notifier = Notifier(store, cfg, tg, "42", now=clock)

    async def no_sleep(_):
        return None

    client = httpx.AsyncClient(transport=fixture_transport(fixtures))
    src = TweedehandsSource(cfg, seen=store.exists, client=client, sleep=no_sleep)
    out = await run_source(src, store, cfg, ModelTable(), now=clock)
    await notifier.deliver(out)
    assert out.seeded == out.fetched > 40 and out.alerts == []
    # Forget one passing listing: it shows up as new in the next run.
    row = store.db.execute("SELECT listing_id FROM listings WHERE title = 'Miele W1 Excellence Active'").fetchone()
    store.db.execute("DELETE FROM listings WHERE listing_id = ?", (row[0],))
    clock.advance(minutes=10)
    out = await run_source(src, store, cfg, ModelTable(), now=clock)
    await notifier.deliver(out)
    assert [a.listing.listing_id for a in out.alerts] == [row[0]]
    assert tg.sent[-1][0] == "alert" and "Miele W1 Excellence Active" in tg.sent[-1][1]
    await client.aclose()


# ------------------------------------------------------------------ M4 fixes


async def test_too_old_listing_price_drop_no_alert(env, cfg):
    await cycle(env, cfg, [L(1, desc="bouwjaar 2014", price=500)])
    out = await cycle(env, cfg, [L(1, desc="bouwjaar 2014", price=350)])  # -30%
    assert out.alerts == []
    out = await cycle(env, cfg, [L(2, title="Miele Novotronic droogkast", desc="", cat=562, price=500),
                                 L(1, desc="bouwjaar 2014", price=350)])
    out = await cycle(env, cfg, [L(2, title="Miele Novotronic droogkast", desc="", cat=562, price=300)])
    assert out.alerts == []


async def test_above_max_drop_still_above_no_alert(env, cfg):
    await cycle(env, cfg, [L(9)])
    await cycle(env, cfg, [L(9), L(1, price=1200)])
    out = await cycle(env, cfg, [L(1, price=1080)])  # -10%, still above the 900 washer max
    assert out.alerts == []
    out = await cycle(env, cfg, [L(1, price=880)])
    assert [(a.kind, a.note) for a in out.alerts] == [(KIND_NEW, "now within your price limit")]
    assert "now within your price limit" in env[3].sent[-1][1]
    out = await cycle(env, cfg, [L(1, price=880)])
    assert out.alerts == []


async def test_pending_cancelled_when_listing_stops_passing(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(9)])
    tg.fail = 1
    await cycle(env, cfg, [L(9), L(1)])
    store.set_setting("max_price:washer", 100.0)  # the pending alert no longer passes
    clock.advance(minutes=30)
    out = await cycle(env, cfg, [L(9)])  # m1 not in this fetch: rebuilt from the DB and re-evaluated
    assert out.alerts == [] and store.row("2ememain", "m1")["alert_pending"] is None


async def test_retry_backoff_and_give_up_after_five(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(9)])
    tg.fail = 99
    await cycle(env, cfg, [L(9), L(1)])  # attempt 1
    assert tg.attempts == 1 and store.row("2ememain", "m1")["alert_attempts"] == 1
    for _ in range(20):  # runs every 10 min; backoff 10, 20, 40, 80 min
        await cycle(env, cfg, [L(9)])
    assert tg.attempts == 5
    r = store.row("2ememain", "m1")
    assert r["alert_pending"] is None and r["alert_failed_at"] is not None
    errors = [h for k, h in tg.sent if k == "msg" and "[ERROR]" in h]
    assert len(errors) == 1 and "failed and was dropped" in errors[0]
    totals = store.run_totals("2ememain", T0 - timedelta(days=1))
    assert totals["failed_sends"] == 5


async def test_400_not_media_fails_at_once(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(9)])
    tg.fail = 1
    tg.error = TelegramError("sendMessage: 400 Bad Request: can't parse entities", 400)
    await cycle(env, cfg, [L(9), L(1)])
    assert store.row("2ememain", "m1")["alert_failed_at"] is not None
    await cycle(env, cfg, [L(9)])
    assert tg.attempts == 1


async def test_400_caption_is_retried(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(9)])
    tg.fail = 1
    tg.error = TelegramError("sendPhoto: 400 Bad Request: message caption is too long", 400)
    await cycle(env, cfg, [L(9), L(1)])
    assert store.row("2ememain", "m1")["alert_failed_at"] is None
    await cycle(env, cfg, [L(9)])
    assert tg.attempts == 2 and tg.sent[-1][0] == "alert"


async def test_drop_buckets_recorded(env, cfg):
    store, clock, src, tg, notifier = env
    await cycle(env, cfg, [L(9)])
    await cycle(env, cfg, [L(1, title="Miele vaatwasser", cat=560), L(2, title="Miele stofzuiger", cat=553),
                           L(3, price=2000), L(4, desc="bouwjaar 2012"),
                           L(5, title="Miele Novotronic droogkast", desc="", cat=562)])
    r = store.last_run("2ememain")
    assert (r["drop_category"], r["drop_keyword"], r["drop_price"], r["drop_too_old"], r["legacy_dropped"]) == \
        (1, 1, 1, 1, 1)


async def test_rescan(env, cfg):
    from miele_monitor.monitor import rescan

    store, clock, src, tg, notifier = env
    batch = [L(i, price=1000) for i in range(25)]
    await cycle(env, cfg, batch)  # seeded, all above the washer max
    store.set_setting("max_price:washer", 1500.0)
    alerts, total = rescan(store, cfg, ModelTable(), clock())
    assert total == 25 and len(alerts) == 20
    await notifier.deliver_alerts(alerts)
    alerts, total = rescan(store, cfg, ModelTable(), clock())
    assert total == 5 and len(alerts) == 5
    clock.advance(days=8)
    await notifier.deliver_alerts(alerts)
    assert rescan(store, cfg, ModelTable(), clock()) == ([], 0)
