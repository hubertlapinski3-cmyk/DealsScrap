"""Add-on server and photo reading, with a fake photo engine (no model download)."""

import base64
import json
import socket
import threading
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer

import pytest

from miele_monitor.config import PhotoConfig, load_config
from miele_monitor.photos import PhotoError, PhotoReader, clean_ocr, evaluate_base, match_years, pack
from miele_monitor.store import Store
from miele_monitor.web import App, load_token, make_handler, parse_price
from miele_monitor.year import load_model_table

NOW = datetime(2026, 12, 23, 9, tzinfo=timezone.utc)
IMG = base64.b64encode(b"fake").decode()


class FakeEngine:
    def __init__(self, text="", vector=(1.0, 0.0)):
        self.t, self.v = text, vector

    def text(self, image):
        if self.t is None:
            raise PhotoError("not a readable image")
        return self.t

    def vector(self, image):
        return list(self.v)


def make_app(root, engine=None):
    cfg = load_config(root / "config.yaml")
    store = Store(":memory:", shared_threads=True)
    return App(cfg, load_model_table(root / "models.yaml"), store,
               PhotoReader(engine, store, PhotoConfig(enabled=True)) if engine else None, now=lambda: NOW)


def card(title, price="150 €", id="1234567", **kw):
    return {"id": id, "title": title, "price": price, "location": "Vilvoorde, VLG · 15 km", **kw}


def one(app, d):
    return app.many({"listings": [d]})["results"][0]


@pytest.mark.parametrize("text,eur", [("150 €", 150), ("€1,200", 1200), ("1.250 €", 1250), ("1 250 €", 1250),
                                      ("€ 99,50", 99.5), ("Gratuit", 0), ("à discuter", None), (None, None)])
def test_parse_price(text, eur):
    assert parse_price(text)[0] == eur


def test_stickers(root):
    app = make_app(root)
    good = one(app, card("Machine à laver Bosch WGG244ZMFG"))
    assert good["show"] and good["rating"] == "good_unconfirmed" and good["year"] == "2019 ou après"
    assert "25 % du neuf (prix neuf 599 €)" in good["details"] and "125 €" in good["question"] and good["new"]
    assert one(app, card("Lave-linge Bosch Maxx", id="22222"))["label"] == "Trop vieux"
    for title in ("Bosch GBH 36 VF-LI", "Schroefmachine", "Lave-linge Samsung"):
        assert not one(app, card(title, id="33333"))["show"]


def test_message_language_exact_year_and_warning(root):
    app = make_app(root)
    r = one(app, card("Wasmachine Bosch", "300 €", description="bouwjaar 2021, zeer goede staat, voorschot gevraagd"))
    assert r["year"] == "2021" and r["question"].startswith("Hallo") and "bouwjaar" not in r["question"]
    assert any("voorschot" in d for d in r["details"])


def test_bad_items_are_skipped(root):
    app = make_app(root)
    assert app.many({"listings": [None, {"id": "../x"}, {"id": "1"}]}) == {"results": []}
    with pytest.raises(ValueError):
        app.many({"listings": "x"})


def test_photo_supplies_brand_and_year(root):
    app = make_app(root, FakeEngine("BOSCH Serie 6 FD 9905 00123"))
    d = card("Machine à laver")
    assert one(app, d) == {"id": "1234567", "show": False, "needs_photo": True}
    r = app.photo({"listing": d, "image": IMG})
    assert r["show"] and r["year"] == "2019" and "plaque" not in r["question"]
    again = one(app, d)
    assert again["year"] == "2019" and not again["needs_photo"]


def test_photo_comparison_gives_a_marked_range(root):
    app = make_app(root, FakeEngine("BOSCH"))
    for i, y in enumerate((2019, 2020, 2021)):
        app.store.add_photo_ref("2ememain", f"m{i}", "bosch", "washer", y, y, pack([1.0, 0.05 * i]), NOW)
    d = card("Machine à laver Bosch")
    assert one(app, d)["needs_photo"]
    r = app.photo({"listing": d, "image": IMG})
    assert r["year"] == "2019 à 2021" and any("ressemblance" in t for t in r["details"])


def test_match_needs_enough_close_photos():
    cfg = PhotoConfig()
    refs = [{"vector": pack([1.0, 0.0]), "year_min": 2019, "year_max": 2019}] * 2
    far = {"vector": pack([0.0, 1.0]), "year_min": 2010, "year_max": 2010}
    assert match_years(pack([1.0, 0.0]), refs + [far], cfg) is None
    assert match_years(pack([1.0, 0.0]), refs * 2 + [far], cfg) == (2019, 2019)


def test_evaluate_base_counts_right_answers():
    s = Store(":memory:")
    for i, y in enumerate((2019, 2019, 2019, 2019)):
        s.add_photo_ref("2ememain", f"m{i}", "bosch", "washer", y, y, pack([1.0, 0.0]), NOW)
    assert evaluate_base(s, PhotoConfig(), out=lambda _: None) == (4, 4, 4)


def test_clean_ocr():
    assert clean_ocr("BOSCH Serie2") == "BOSCH Serie 2" and clean_ocr("Serie|6") == "Serie 6"


def test_list_page_escapes_and_sorts(root):
    app = make_app(root)
    one(app, card("Lave-linge Bosch <script>x</script>", "300 €", id="11111"))
    one(app, card("Lave-linge Bosch Serie 4", "100 €", id="22222"))
    html = app.listing_page({"tout": ["1"]})
    assert "<script>" not in html and html.index("100 €") < html.index("300 €")


def test_http_auth(root, tmp_path):
    token = load_token(tmp_path)
    assert load_token(tmp_path) == token and (tmp_path / "web_token").stat().st_mode & 0o077 == 0
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(make_app(root), token))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"

    def status(path, headers=None, data=None):
        try:
            with urllib.request.urlopen(urllib.request.Request(base + path, data, headers or {}), timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    idle = socket.create_connection(("127.0.0.1", httpd.server_port))  # a spare browser connection must not block
    try:
        assert status("/")[0] == 401
        assert status("/", {"Cookie": f"dealsscrap={token}"})[0] == 200
        assert status("/api/health")[0] == 401
        assert status("/api/evaluate", data=b"{}")[0] == 401
        assert status("/api/health", {"X-Token": token}) == (200, b'{"ok": true, "photos": false}')
        assert status("/api/evaluate", {"X-Token": token}, b"nope")[0] == 400
        assert json.loads(status("/api/evaluate", {"X-Token": token}, b'{"listings": []}')[1]) == {"results": []}
    finally:
        idle.close()
        httpd.shutdown()
        httpd.server_close()
