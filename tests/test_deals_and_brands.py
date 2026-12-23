"""Bosch and Miele, dishwashers, year ranges, buyer requirements and deal rating."""

from datetime import date, datetime, timezone

import pytest

from miele_monitor.config import DealConfig, load_config
from miele_monitor.deals import FAIR, GOOD, HIGH, NO_PRICE, Dealer, PriceTable, load_prices
from miele_monitor.models import Listing
from miele_monitor.pipeline import evaluate, rate
from miele_monitor.store import Store
from miele_monitor.year import code_brand, extract_model_codes, load_model_table

NOW = datetime(2026, 12, 23, 9, tzinfo=timezone.utc)
TODAY = date(2026, 12, 23)


@pytest.fixture
def cfg(root):
    return load_config(root / "config.yaml")


@pytest.fixture
def table(root):
    return load_model_table(root / "models.yaml")


def ev(cfg, table, title, desc="", price=300.0, **kw):
    x = Listing(source="facebook", listing_id="12345", url="https://www.facebook.com/marketplace/item/12345/",
                title=title, description=desc, price_eur=price, price_type="fixed", **kw)
    return evaluate(x, cfg, table, TODAY)


def test_config_runs_about_five_times_a_day(cfg):
    s = cfg.sources["tweedehands"]
    per_day = 24 * 60 / (s.interval_min + s.jitter_sec / 120)
    assert 4.9 <= per_day <= 5.1
    assert cfg.brands == ("miele", "bosch") and cfg.filters.min_year == 2018


@pytest.mark.parametrize("text,codes", [
    ("Bosch WAN28K93 wasmachine", ["WAN28K93"]),
    ("Bosch wgg244zmfg", ["WGG244ZMFG"]),
    ("Bosch SMS46CW01E", ["SMS46CW01E"]),
    ("Bosch WAN28 lave-linge", ["WAN28"]),
    ("wasmachine Bosch, was 10 kg en was 1400 toeren", []),
    ("Miele WWD 320 WPS", ["WWD320"]),
    ("Miele WQ 1000 WPS Nova Edition", ["WQ1000"]),
])
def test_codes_by_brand(text, codes):
    assert extract_model_codes(text) == codes


@pytest.mark.parametrize("code,brand", [("WTW870", "miele"), ("WTW87680", "bosch"), ("WAN28", "bosch"),
                                        ("G7210", "miele"), ("SMV4ECX27E", "bosch"), ("WQ1000", "miele")])
def test_code_brand(code, brand):
    assert code_brand(code) == brand


@pytest.mark.parametrize("title,desc,label,dropped", [
    ("Machine à laver Bosch", "plaque FD 9805 00123", "2018", None),
    ("Machine à laver Bosch", "FD9712", "2017", "too old"),
    ("Machine à laver Bosch", "FD 0112", "2021", None),
    ("Lave-linge Bosch WAX32M92", "", "2019 ou après", None),
    ("Lave-linge Bosch WGG244ZMFG", "", "2019 ou après", None),
    ("Lave-linge Bosch WAT28411", "", "2022 ou avant", None),
    ("Lave-linge Bosch Maxx 6", "", "2017 ou avant", "too old"),
    ("Lave-linge Bosch Serie 4", "", "année inconnue", None),
    ("Lave-linge Bosch Serie 4", "acheté en 2020", "2019 à 2020", None),
    ("Lave-vaisselle encastrable Miele G 7210 SCi", "", "2018 ou après", None),
    ("Lave-vaisselle encastrable Miele G 6410 SCi", "", "2013 ou après", None),
    ("Wasmachine Miele WWD 320 WPS", "", "2018 ou après", None),
    ("Wasmachine Miele WKF 311", "", "2013 à 2019", None),
    ("Wasmachine Miele W 3241", "", "année inconnue", "too old"),
])
def test_year_ranges(cfg, table, title, desc, label, dropped):
    c = ev(cfg, table, title, desc)
    assert c.year.range_label() == label
    assert c.dropped is None if dropped is None else c.dropped.startswith(dropped)


def test_text_beats_model_table(cfg, table):
    c = ev(cfg, table, "Lave-linge Bosch WAX32M92", "bouwjaar 2023")
    assert c.year.range_label() == "2023" and c.year.status == "confirmed"


@pytest.mark.parametrize("title,desc,reason", [
    ("Sèche-linge Bosch à condensation", "", "spec: not a heat pump"),
    ("Sèche-linge Bosch WTG86481", "", "spec: not a heat pump"),
    ("Droogkast Miele met luchtafvoer", "", "spec: not a heat pump"),
    ("Lave-vaisselle Bosch pose libre", "", "spec: free-standing"),
    ("Lave-vaisselle Bosch SMS46CW01E", "", "spec: free-standing"),
    ("Lave-vaisselle Miele G 5611 SC", "", "spec: free-standing"),
    ("Lave-linge Bosch 11 kg", "", "spec: 11 kg"),
    ("Bosch wasmachine bovenlader", "", "spec: top loader"),
    ("Wasmachine Bosch speelgoed", "", "product:"),
    ("Machine à laver Bosch en panne", "", "exclude word"),
])
def test_requirements_drop(cfg, table, title, desc, reason):
    assert ev(cfg, table, title, desc).dropped.startswith(reason)


@pytest.mark.parametrize("title,check", [
    ("Sèche-linge Bosch pompe à chaleur condensation", []),
    ("Sèche-linge Bosch WTW87541", []),
    ("Sèche-linge Miele T1", ["pompe à chaleur à vérifier"]),
    ("Lave-vaisselle Bosch SMV46KX00E", []),
    ("Lave-vaisselle Bosch", ["encastrable à vérifier"]),
    ("Lave-linge Bosch 10 kg top état", []),
])
def test_requirements_keep(cfg, table, title, check):
    c = ev(cfg, table, title)
    assert c.dropped is None and c.specs.to_check == check


def test_other_bosch_products_are_ignored(cfg, table):
    assert not ev(cfg, table, "Bosch GBH 36 VF-LI Professional").classification.accepted


def prices():
    return PriceTable([("bosch", "washer", "WGG244ZMFG", 600.0, "A"), ("bosch", "washer", "WGG244ZMFG", 800.0, "B"),
                       ("bosch", "washer", "WAN2827KFG", 800.0, "A"), ("bosch", "washer", "WGB256AVFG", 1300.0, "A")])


def test_new_price_lowest_exact_then_equivalent():
    p = prices()
    assert (p.lookup("bosch", "washer", "WGG244ZM").eur, p.lookup("bosch", "washer", "WGG244ZM").exact) == (600, True)
    assert (p.lookup("bosch", "washer", "WAT28411").eur, p.lookup("bosch", "washer", None).exact) == (800, False)
    assert p.lookup("miele", "washer", None) is None


def add(store, i, price, **kw):
    store.upsert_listing(**{**dict(source="2ememain", listing_id=f"m{i}", url="https://x", title="t", type_="washer",
                                   model_code=None, year_status=None, year_value=None, year_reason=None,
                                   price_eur=price, price_type="fixed", location="", distance_km=None, now=NOW,
                                   brand="bosch"), **kw})


def rating(store, price):
    return Dealer(prices(), store, DealConfig()).rate(key=("facebook", "1"), brand="bosch", typ="washer", code=None,
                                                      price=price, now=NOW)


def test_rating_needs_both_conditions():
    s = Store(":memory:")
    assert rating(s, 400).rating == GOOD and rating(s, 401).rating == HIGH  # new price alone
    for i, p in enumerate([250, 300, 350, 400, 450]):
        add(s, i, p)
    add(s, 90, 10, drop_reason="exclude word: defect")
    add(s, 91, 10, brand="miele")
    d = rating(s, 300)
    assert (d.rating, d.comparable_median, d.comparable_count) == (GOOD, 350, 5)
    assert d.details_fr()[0] == "bon prix jusqu'à 350 €"
    assert rating(Store(":memory:"), 300).details_fr()[0] == "bon prix jusqu'à 400 €"
    assert rating(s, 380).rating == FAIR  # under half the new price, but dearer than the others
    assert rating(s, 500).rating == HIGH
    assert rating(s, None).rating == rating(s, 1).rating == NO_PRICE
    assert rating(s, 40).suspicious


def test_only_deals_reason_allows_a_later_price_cut(cfg, table):
    c = rate(ev(cfg, table, "Lave-linge Bosch Serie 4", price=790.0),
             Dealer(prices(), Store(":memory:"), cfg.deals), NOW, only_deals=True)
    assert c.dropped.startswith("price")


def test_shipped_prices_load(root):
    p = load_prices(root / "prices.csv")
    built_in = p.lookup("miele", "dishwasher", None, built_in_only=True).eur
    assert built_in >= p.lookup("miele", "dishwasher", None).eur
    assert p.lookup("bosch", "washer", "WGG244ZMFG").eur == 599


def test_setyear_accepts_bosch_codes(cfg, table):
    from miele_monitor.commands import CommandHandler

    s = Store(":memory:")
    h = CommandHandler(s, cfg, table, "1", sources=[], now=lambda: NOW)
    assert "WAN28K93" in h.handle("1", "/setyear WAN28K93 2020") and s.overrides()["WAN28K93"] == (2020, None)
    assert "not a model code" in h.handle("1", "/setyear WASMACHINE 2020")


def test_old_database_is_upgraded(tmp_path):
    import sqlite3

    from miele_monitor.store import MIGRATIONS

    db = sqlite3.connect(tmp_path / "monitor.db")
    for sql in MIGRATIONS[:2]:
        db.executescript(sql + ";")
    db.executescript("CREATE TABLE schema_version (version INTEGER NOT NULL); INSERT INTO schema_version VALUES (2);")
    db.execute("INSERT INTO listings (source, listing_id, url, title, first_seen, last_seen) VALUES ('2ememain','m1','u','t','x','x')")
    db.commit()
    db.close()
    s = Store(tmp_path / "monitor.db")
    assert s.row("2ememain", "m1")["brand"] == "miele" and s.schema_version() == len(MIGRATIONS)
