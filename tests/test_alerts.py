from miele_monitor.alerts import (
    EPREL_SEARCH_URL,
    KIND_DROP,
    KIND_NEW,
    SELLER_QUESTION,
    Alert,
    detect_language,
    eprel_link,
)
from miele_monitor.classify import Classification
from miele_monitor.models import PRICE_BID_FROM, PRICE_FIXED, Listing
from miele_monitor.notify import CAPTION_MAX
from miele_monitor.pipeline import Candidate, detail_priority
from miele_monitor.year import LIKELY, UNKNOWN, YearResult


def cand(title="Miele wasmachine", desc="", price=250.0, ptype=PRICE_FIXED, status=UNKNOWN, code=None,
         verified=False, typ="washer"):
    x = Listing(source="2ememain", listing_id="m1", url="https://www.2ememain.be/v/a/b/m1-x?a=1&b=2", title=title,
                description=desc, price_eur=price, price_type=ptype, location="Jette", distance_km=4.2)
    return Candidate(x, Classification(typ, "category", ["wasmachine"]),
                     YearResult(status, 2021 if status == LIKELY else None, "bought 2021" if status == LIKELY else "",
                                code, [], verified))


def test_language_detection():
    assert detect_language("Machine à laver Miele en très bon état, fonctionne parfaitement") == "fr"
    assert detect_language("Miele wasmachine in goede staat, werkt perfect") == "nl"
    assert detect_language("Miele W1") == "nl"  # default


def test_unknown_alert_has_prefix_question_and_eprel():
    a = Alert(KIND_NEW, cand(title="Lave-linge Miele WWD 320", desc="très bon état, fonctionne", code="WWD320"))
    html = a.html()
    assert html.startswith("<b>[?] [NEW] 2ememain</b>")
    assert SELLER_QUESTION["fr"].replace("'", "&#x27;") in html
    assert "modelIdentifier=WWD320" in html and "EPREL" in html
    assert "&amp;b=2" in html  # URL escaped inside href
    assert "Ask the seller: Bonjour" in a.text()


def test_known_year_alert_no_question_no_eprel_when_verified():
    a = Alert(KIND_NEW, cand(status=LIKELY, code="WWD320", verified=True))
    html = a.html()
    assert not html.startswith("<b>[?]") and "Ask the seller" not in html and "EPREL" not in html
    assert "Year: likely 2021+ (bought 2021)" in html


def test_price_drop_line():
    a = Alert(KIND_DROP, cand(price=200.0, ptype=PRICE_BID_FROM, status=LIKELY), old_price=260.0)
    assert "bid from € 200 (was € 260)" in a.text()


def test_html_escaping_and_caption_limit():
    title = "<script>alert(1)</script> & " + "Miele " * 400
    a = Alert(KIND_NEW, cand(title=title, desc="x" * 3000))
    html = a.html()
    assert len(html) <= CAPTION_MAX
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert html.rstrip().endswith("open listing</a>")


def test_sort_known_years_first():
    alerts = [Alert(KIND_NEW, cand(status=UNKNOWN)), Alert(KIND_NEW, cand(status=LIKELY))]
    assert [a.sort_key for a in sorted(alerts, key=lambda a: a.sort_key)] == [1, 2]


def test_eprel_link_constant_format():
    # TODO(verify) in alerts.py: update this test together with EPREL_SEARCH_URL once checked in a browser.
    assert EPREL_SEARCH_URL == "https://eprel.ec.europa.eu/screen/product/{group}?modelIdentifier={model}"
    assert eprel_link("KFN4795", "fridge") == \
        "https://eprel.ec.europa.eu/screen/product/refrigeratingappliances2019?modelIdentifier=KFN4795"


def test_detail_priority():
    a = cand(price=400.0)
    b = cand(price=100.0)
    c = cand(price=None)
    d = cand(price=900.0, code="WWD320")
    for i, x in enumerate((a, b, c, d)):
        x.listing.listing_id = f"m{i}"
    order = detail_priority([a, b, c, d], 3)
    assert [x.listing.listing_id for x in order] == ["m3", "m1", "m0"]


def test_test_alert_samples_render(root):
    import importlib.util
    import sys

    sys.path.insert(0, str(root / "scripts"))
    spec = importlib.util.spec_from_file_location("test_alert_script", root / "scripts" / "test_alert.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    a, b = mod.samples()
    assert "&lt;sample&gt; &amp; co" in a.html() and "[?]" not in a.html()
    assert b.html().startswith("<b>[?] [NEW] 2ememain</b>") and "Bonjour" in b.html()
