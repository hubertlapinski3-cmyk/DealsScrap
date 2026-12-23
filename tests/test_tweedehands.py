import json
from datetime import date, datetime, timezone

import httpx
import pytest
import respx

from miele_monitor.config import load_config
from miele_monitor.models import PRICE_BID_FROM, PRICE_FIXED, PRICE_FREE, PRICE_ON_REQUEST, PRICE_UNKNOWN
from miele_monitor.sources.base import SourceError, SourceHealth
from miele_monitor.sources.tweedehands import (
    CATEGORY_EXCLUDED,
    ROUTE_EXCLUDE,
    ROUTE_KEYWORDS,
    ROUTE_TYPE,
    SOURCE,
    TweedehandsSource,
    extract_next_data_search,
    parse_detail,
    parse_listing_date,
    parse_price,
    parse_search,
    route_category,
)

DOMAIN = "www.2ememain.be"
TODAY = date(2026, 12, 9)

SEARCH_FIXTURES = {
    "search_l1_537_nopostcode.json": 30,
    "search_l1_537_postcode_1000_60km.json": 30,
    "search_l2_white_goods_postcode_1000_60km.json": 30,
    "search_nl_l1_537_offset30.json": 30,
    "search_nocat_postcode_1000_60km.json": 30,
}


def load(fixtures, name):
    return json.loads((fixtures / name).read_text(encoding="utf-8"))


def by_id(listings):
    return {x.listing_id: x for x in listings}


# ------------------------------------------------------------------ parser


@pytest.mark.parametrize("name,count", SEARCH_FIXTURES.items())
def test_counts_and_invariants(fixtures, name, count):
    data = load(fixtures, name)
    out = parse_search(data, DOMAIN, TODAY)
    assert len(out) == count
    top_ids = {t["itemId"] for t in data["topBlock"]}
    for x in out:
        assert x.source == SOURCE
        assert x.listing_id not in top_ids
        assert x.url.startswith(f"https://{DOMAIN}/v/") and x.listing_id in x.url
        assert x.title
        assert x.image_url is None or x.image_url.startswith("https://")
        assert x.distance_km is None or x.distance_km >= 0
        assert x.raw  # kept in memory


def test_topblock_skipped_by_default_and_included_on_flag(fixtures):
    data = load(fixtures, "search_nocat_postcode_1000_60km.json")
    assert len(data["topBlock"]) == 3
    default = parse_search(data, DOMAIN, TODAY)
    assert not any(x.commercial for x in default)
    with_ads = parse_search(data, DOMAIN, TODAY, include_business_ads=True)
    assert len(with_ads) == 33
    assert sum(x.commercial for x in with_ads) == 3
    assert all(x.listing_id.startswith("a") for x in with_ads if x.commercial)


def test_field_mapping_min_bid(fixtures):
    x = by_id(parse_search(load(fixtures, "search_l2_white_goods_postcode_1000_60km.json"), DOMAIN, TODAY))["m2475114387"]
    assert x.title == "Miele WKB 120 WPS A+++ 8 kg 1600 toeren"
    assert x.price_eur == 350.0 and x.price_type == PRICE_BID_FROM
    assert x.location == "Mechelen" and x.distance_km == 21.0
    assert x.category_id == 563
    assert x.posted_at_approx == TODAY
    assert x.image_url.startswith("https://images.2dehands.com/api/v1/hz-twh-pro-listing/images/6e79db75")
    assert x.lat == pytest.approx(51.035, abs=0.01)
    assert not x.promoted and not x.commercial


def test_dagtopper_is_flagged_not_special(fixtures):
    x = by_id(parse_search(load(fixtures, "search_l2_white_goods_postcode_1000_60km.json"), DOMAIN, TODAY))["m2469870623"]
    assert x.promoted is True
    assert x.price_eur == 475.0 and x.price_type == PRICE_FIXED
    assert x.category_id == 563


def test_every_price_type_from_fixtures(fixtures):
    nocat = by_id(parse_search(load(fixtures, "search_l1_537_nopostcode.json"), DOMAIN, TODAY))
    pc = by_id(parse_search(load(fixtures, "search_l1_537_postcode_1000_60km.json"), DOMAIN, TODAY))
    assert (nocat["m2475184363"].price_eur, nocat["m2475184363"].price_type) == (None, PRICE_ON_REQUEST)  # SEE_DESCRIPTION
    assert (nocat["m2475094734"].price_eur, nocat["m2475094734"].price_type) == (None, PRICE_ON_REQUEST)  # FAST_BID
    assert (pc["m2475007296"].price_eur, pc["m2475007296"].price_type) == (0.0, PRICE_FREE)
    assert (nocat["m2474777286"].price_eur, nocat["m2474777286"].price_type) == (575.0, PRICE_BID_FROM)
    assert (pc["m2467206820"].price_eur, pc["m2467206820"].price_type) == (550.0, PRICE_FIXED)


@pytest.mark.parametrize("info,expected", [
    ({"priceCents": 12345, "priceType": "FIXED"}, (123.45, PRICE_FIXED)),
    ({"priceCents": 5000, "priceType": "MIN_BID"}, (50.0, PRICE_BID_FROM)),
    ({"priceCents": 0, "priceType": "FREE"}, (0.0, PRICE_FREE)),
    ({"priceCents": 0, "priceType": "FAST_BID"}, (None, PRICE_ON_REQUEST)),
    ({"priceCents": 0, "priceType": "SEE_DESCRIPTION"}, (None, PRICE_ON_REQUEST)),
    ({"priceType": "FIXED"}, (None, PRICE_UNKNOWN)),
    ({"priceCents": "100", "priceType": "FIXED"}, (None, PRICE_UNKNOWN)),
    ({"priceCents": 100, "priceType": "SOMETHING_NEW"}, (None, PRICE_UNKNOWN)),
    (None, (None, PRICE_UNKNOWN)),
])
def test_parse_price(info, expected):
    assert parse_price(info) == expected


def test_distance_sentinel(fixtures):
    out = parse_search(load(fixtures, "search_l1_537_nopostcode.json"), DOMAIN, TODAY)
    assert all(x.distance_km is None for x in out)
    assert all(x.lat is not None for x in out)


def test_image_prefix_and_first_only():
    item = {"itemId": "m1", "vipUrl": "/v/a/b/m1-x", "title": "t",
            "imageUrls": ["//img.example/1.jpg", "//img.example/2.jpg"]}
    x = parse_search({"listings": [item]}, DOMAIN, TODAY)[0]
    assert x.image_url == "https://img.example/1.jpg"
    item["imageUrls"] = ["http://insecure/1.jpg"]
    assert parse_search({"listings": [item]}, DOMAIN, TODAY)[0].image_url is None
    del item["imageUrls"]
    assert parse_search({"listings": [item]}, DOMAIN, TODAY)[0].image_url is None


def test_dates_from_fixtures(fixtures):
    l2 = parse_search(load(fixtures, "search_l2_white_goods_postcode_1000_60km.json"), DOMAIN, TODAY)
    nl = parse_search(load(fixtures, "search_nl_l1_537_offset30.json"), DOMAIN, TODAY)
    days = {x.raw["date"]: x.posted_at_approx for x in l2 + nl}
    assert days["Aujourd'hui"] == TODAY
    assert days["Hier"] == date(2026, 12, 8)
    assert days["Avant-hier"] == date(2026, 12, 7)
    assert days["Gisteren"] == date(2026, 12, 8)
    assert days["Eergisteren"] == date(2026, 12, 7)
    assert days["6 déc. 26"] == date(2026, 12, 6)


@pytest.mark.parametrize("text,expected", [
    ("Aujourd'hui", TODAY), ("aujourd’hui", TODAY), ("Vandaag", TODAY),
    ("Hier", date(2026, 12, 8)), ("Gisteren", date(2026, 12, 8)),
    ("Avant-hier", date(2026, 12, 7)), ("Eergisteren", date(2026, 12, 7)),
    ("3 janv. 26", date(2026, 1, 3)), ("14 févr. 26", date(2026, 2, 14)), ("1 mars 26", date(2026, 3, 1)),
    ("2 avr. 26", date(2026, 4, 2)), ("5 mai 26", date(2026, 5, 5)), ("6 juin 26", date(2026, 6, 6)),
    ("7 juil. 26", date(2026, 7, 7)), ("8 août 26", date(2026, 8, 8)), ("9 sept. 26", date(2026, 9, 9)),
    ("10 oct. 25", date(2025, 10, 10)), ("11 nov. 25", date(2025, 11, 11)), ("12 déc. 25", date(2025, 12, 12)),
    ("3 jan. 26", date(2026, 1, 3)), ("14 feb. 26", date(2026, 2, 14)), ("1 mrt. 26", date(2026, 3, 1)),
    ("2 apr. 26", date(2026, 4, 2)), ("5 mei 26", date(2026, 5, 5)), ("6 jun. 26", date(2026, 6, 6)),
    ("7 jul. 26", date(2026, 7, 7)), ("8 aug. 26", date(2026, 8, 8)), ("9 sep. 26", date(2026, 9, 9)),
    ("10 okt. 25", date(2025, 10, 10)), ("11 nov. 25", date(2025, 11, 11)), ("12 dec. 25", date(2025, 12, 12)),
    ("12 dec 2025", date(2025, 12, 12)),
    ("31 févr. 26", None), ("12 foo. 26", None), ("last week", None), ("", None), (None, None), (17, None),
])
def test_parse_listing_date(text, expected):
    assert parse_listing_date(text, TODAY) == expected


def test_malformed_items_dropped():
    data = {"listings": [None, {"itemId": "x1"}, {"itemId": "m1", "vipUrl": "https://evil/"},
                         {"itemId": "m2", "vipUrl": "/v/ok/m2", "title": 5, "location": "nope", "priceInfo": []}]}
    out = parse_search(data, DOMAIN, TODAY)
    assert [x.listing_id for x in out] == ["m2"]
    assert out[0].title == "" and out[0].price_type == PRICE_UNKNOWN and out[0].location == ""


def test_missing_listings_raises():
    with pytest.raises(SourceError):
        parse_search({"error": "x"}, DOMAIN, TODAY)


def test_next_data_fallback_page(fixtures):
    html = (fixtures / "search_page_lave_linge_next_data.html").read_text(encoding="utf-8")
    data = extract_next_data_search(html)
    out = parse_search(data, DOMAIN, TODAY)
    assert len(out) >= 20
    assert all(x.category_id == 563 for x in out)
    assert extract_next_data_search("<html></html>") is None


# ------------------------------------------------------------------ category routing


@pytest.mark.parametrize("cid,kind,typ", [
    (563, ROUTE_TYPE, "washer"),
    (562, ROUTE_TYPE, "dryer"),
    (3170, ROUTE_TYPE, "washer_dryer"),
    (544, ROUTE_TYPE, "fridge"),
    (540, ROUTE_TYPE, "freezer"),
    (2899, ROUTE_KEYWORDS, None),
    (560, ROUTE_EXCLUDE, None), (556, ROUTE_EXCLUDE, None), (552, ROUTE_EXCLUDE, None),
    (546, ROUTE_EXCLUDE, None), (545, ROUTE_EXCLUDE, None), (3182, ROUTE_EXCLUDE, None),
    (1982, ROUTE_EXCLUDE, None),
    (553, ROUTE_KEYWORDS, None), (526, ROUTE_KEYWORDS, None), (None, ROUTE_KEYWORDS, None),
])
def test_route_category(cid, kind, typ):
    r = route_category(cid)
    assert r.kind == kind and r.type == typ


def test_route_2899_restricted_to_laundry():
    assert route_category(2899).allowed == ("washer_dryer", "dryer", "washer")
    assert len(CATEGORY_EXCLUDED) == 7


# ------------------------------------------------------------------ detail page


def test_detail_html_path(fixtures):
    html = (fixtures / "vip_seche_linge.html").read_text(encoding="utf-8")
    d = parse_detail(html)
    assert d.description_source == "html"
    assert d.description.startswith("La meilleure qualité de MIELE !\nSécheur à condensation")
    assert len(d.description) > 200  # longer than the search snippet
    assert "<" not in d.description
    assert d.posted_at == datetime(2026, 12, 8, 23, 11, 59, tzinfo=timezone.utc)
    assert d.category_id == 562


def test_detail_config_path(fixtures):
    html = (fixtures / "vip_seche_linge.html").read_text(encoding="utf-8")
    marker = '"itemId":"m2475094734",'
    patched = html.replace(marker, marker + '"description":"Gekocht in 2021<br />Model TWD 360 WP &amp; app",', 1)
    assert patched != html
    d = parse_detail(patched)
    assert d.description_source == "config"
    assert d.description == "Gekocht in 2021\nModel TWD 360 WP & app"


def test_detail_class_suffix_tolerated():
    html = ('<div class="x Description-module-description_ab12 y"><p>Lijn 1</p>'
            '<p>Lijn <b>2</b><br/>Lijn 3</p></div><div class="Description-module-descriptionTitle">no</div>')
    d = parse_detail(html)
    assert d.description == "Lijn 1\nLijn 2\nLijn 3"
    assert d.posted_at is None


def test_detail_garbage():
    d = parse_detail("<html><script>window.__CONFIG__ = {broken;</script></html>")
    assert d.description is None and d.posted_at is None


# ------------------------------------------------------------------ client


@pytest.fixture
def cfg(root):
    return load_config(root / "tests" / "fixtures" / "config_miele.yaml")


class Sleeps:
    def __init__(self):
        self.calls = []

    async def __call__(self, s):
        self.calls.append(s)


def make_source(cfg, seen=lambda s, i: False, **kw):
    sleeps = Sleeps()
    client = httpx.AsyncClient()
    src = TweedehandsSource(cfg, seen=seen, client=client, sleep=sleeps, **kw)
    return src, sleeps, client


def page(fixtures, name):
    return httpx.Response(200, json=load(fixtures, name))


def test_search_params(cfg):
    src, _, _ = make_source(cfg)
    a = src.search_params(with_category=True, offset=0)
    assert ("l1CategoryId", "537") in a
    assert [v for k, v in a if k == "l2CategoryIds"] == ["563", "562", "3170", "544", "540"]
    assert ("postcode", "1000") in a and ("distanceMeters", "60000") in a
    assert ("sortBy", "SORT_INDEX") in a and ("sortOrder", "DECREASING") in a and ("limit", "30") in a
    b = src.search_params(with_category=False, offset=30)
    assert not any(k.startswith("l1") or k.startswith("l2") for k, _ in b)
    assert ("offset", "30") in b


@respx.mock
async def test_fetch_two_queries_merged_and_page2_when_all_unseen(cfg, fixtures):
    route = respx.get(f"https://{DOMAIN}/lrp/api/search").mock(side_effect=[
        page(fixtures, "search_l2_white_goods_postcode_1000_60km.json"),  # A p1
        page(fixtures, "search_l1_537_postcode_1000_60km.json"),  # A p2 (all unseen)
        page(fixtures, "search_nocat_postcode_1000_60km.json"),  # B p1
        page(fixtures, "search_nl_l1_537_offset30.json"),  # B p2
    ])
    src, sleeps, client = make_source(cfg)
    out = await src.fetch()
    assert route.call_count == 4
    assert len({x.listing_id for x in out}) == len(out)
    assert src.last_primary_count == 60
    offsets = [c.request.url.params["offset"] for c in route.calls]
    assert offsets == ["0", "30", "0", "30"]
    assert len(sleeps.calls) == 3 and all(1.0 <= s <= 3.0 for s in sleeps.calls)
    await client.aclose()


@respx.mock
async def test_no_page2_when_some_seen(cfg, fixtures):
    nocat_ids = {x["itemId"] for x in load(fixtures, "search_nocat_postcode_1000_60km.json")["listings"]}
    seen_id = next(x["itemId"] for x in load(fixtures, "search_l2_white_goods_postcode_1000_60km.json")["listings"]
                   if x["itemId"] not in nocat_ids)
    route = respx.get(f"https://{DOMAIN}/lrp/api/search").mock(side_effect=[
        page(fixtures, "search_l2_white_goods_postcode_1000_60km.json"),
        page(fixtures, "search_nocat_postcode_1000_60km.json"),
        page(fixtures, "search_nl_l1_537_offset30.json"),
    ])
    src, _, client = make_source(cfg, seen=lambda s, i: i == seen_id)
    await src.fetch()
    assert [c.request.url.params["offset"] for c in route.calls] == ["0", "0", "30"]
    await client.aclose()


@respx.mock
async def test_backoff_then_success(cfg, fixtures):
    respx.get(f"https://{DOMAIN}/lrp/api/search").mock(side_effect=[
        httpx.Response(429, headers={"Retry-After": "60"}),
        httpx.Response(503),
        page(fixtures, "search_l2_white_goods_postcode_1000_60km.json"),
        page(fixtures, "search_nocat_postcode_1000_60km.json"),
    ])
    src, sleeps, client = make_source(cfg, seen=lambda s, i: True)
    out = await src.fetch()
    assert out
    assert 60 in sleeps.calls  # Retry-After honoured
    assert 15 in sleeps.calls  # 5 * 3**1
    await client.aclose()


@respx.mock
async def test_query_a_failure_fails_run(cfg):
    respx.get(f"https://{DOMAIN}/lrp/api/search").mock(return_value=httpx.Response(403))
    src, sleeps, client = make_source(cfg)
    with pytest.raises(SourceError, match="403"):
        await src.fetch()
    await client.aclose()


@respx.mock
async def test_404_not_retried(cfg):
    route = respx.get(f"https://{DOMAIN}/lrp/api/search").mock(return_value=httpx.Response(404))
    src, _, client = make_source(cfg)
    with pytest.raises(SourceError):
        await src.fetch()
    assert route.call_count == 1
    await client.aclose()


@respx.mock
async def test_query_b_failure_keeps_a(cfg, fixtures):
    respx.get(f"https://{DOMAIN}/lrp/api/search").mock(side_effect=[
        page(fixtures, "search_l2_white_goods_postcode_1000_60km.json"),
        httpx.Response(500), httpx.Response(500), httpx.Response(500),
    ])
    src, _, client = make_source(cfg, seen=lambda s, i: True)
    out = await src.fetch()
    assert len(out) == 30 and "without category" in (src.last_warning or "")
    await client.aclose()


@respx.mock
async def test_enrich_success_and_failure(cfg, fixtures):
    data = load(fixtures, "search_l1_537_nopostcode.json")
    x = by_id(parse_search(data, DOMAIN, TODAY))["m2475094734"]
    vip = f"https://{DOMAIN}/v/electromenager/seche-linge/m2475094734-sechoir-miele"
    assert x.url == vip
    respx.get(vip).mock(return_value=httpx.Response(200, text=(fixtures / "vip_seche_linge.html").read_text(encoding="utf-8")))
    src, _, client = make_source(cfg)
    short = len(x.description)
    assert await src.enrich(x) is True
    assert len(x.description) > short and x.posted_at is not None and x.detail_fetched

    y = by_id(parse_search(data, DOMAIN, TODAY))["m2475184363"]
    respx.get(y.url).mock(side_effect=httpx.ConnectError("down"))
    assert await src.enrich(y) is False
    assert not y.detail_fetched
    await client.aclose()


def test_domain_validated(cfg):
    cfg.sources["tweedehands"].extra["domain"] = "evil.example"
    with pytest.raises(ValueError):
        TweedehandsSource(cfg, seen=lambda s, i: False, client=httpx.AsyncClient())


# ------------------------------------------------------------------ health


def test_health_pause_after_three_failures():
    t = [1000.0]
    h = SourceHealth("tweedehands", clock=lambda: t[0])
    assert h.record_failure("e1") is None
    assert h.record_failure("e2") is None
    ev = h.record_failure("e3")
    assert ev and ev.kind == "paused" and "e3" in ev.message
    assert h.is_paused()
    t[0] += 30 * 60 + 1
    assert not h.is_paused()


def test_health_zero_results_once():
    h = SourceHealth("tweedehands")
    assert h.record_success(0) is None
    assert h.record_success(0) is None
    ev = h.record_success(0)
    assert ev and ev.kind == "probable_breakage"
    assert h.record_success(0) is None  # alerted once
    assert h.record_success(5).kind == "recovered"
