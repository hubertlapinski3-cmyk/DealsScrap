"""Telegram bot: good deals sent by itself, screenshots, plates and text rated on request."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest

from miele_monitor.alerts import CAPTION_MAX, KIND_NEW, Alert
from miele_monitor.config import PhotoConfig, load_config
from miele_monitor.models import PRICE_FIXED, Listing
from miele_monitor.monitor import Notifier
from miele_monitor.notify import TelegramClient, TelegramError
from miele_monitor.phone import ASK_CAPTURE, NO_PHOTO, NOTHING, PhoneAssistant, single_listing, split_cards
from miele_monitor.photos import PhotoReader, TextBox, clean_ocr
from miele_monitor.service import Service
from miele_monitor.sources.base import Source
from miele_monitor.store import Store
from miele_monitor.web import App
from miele_monitor.year import load_model_table

NOW = datetime(2026, 12, 23, 9, tzinfo=timezone.utc)


class FakeSource(Source):
    name = "tweedehands"
    listing_source = "2ememain"

    def __init__(self):
        self.batches = []
        self.last_primary_count = None

    async def fetch(self):
        found = self.batches.pop(0)
        self.last_primary_count = len(found)
        return found

    async def aclose(self):
        pass


class FakeTG:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat, html, disable_preview=False):
        self.sent.append(html)

    async def send_alert(self, chat, caption, text, image):
        self.sent.append(caption)

    def texts(self):
        return self.sent


def upd(uid, text, chat=42):
    return {"update_id": uid, "message": {"chat": {"id": chat}, "text": text}}


def B(text, x=0.04, top=0.1):
    return TextBox(text, x, top, top + 0.03)


class BoxEngine:
    def __init__(self, boxes):
        self.b = boxes

    def boxes(self, image):
        return self.b

    def text(self, image):
        return ""

    def vector(self, image):
        return [1.0, 0.0]


def app_for(root, boxes=None):
    cfg = load_config(root / "config.yaml")
    store = Store(":memory:")
    photos = PhotoReader(BoxEngine(boxes), store, PhotoConfig(enabled=True)) if boxes is not None else None
    return App(cfg, load_model_table(root / "models.yaml"), store, photos, now=lambda: NOW)


def ad(i, price, title="Bosch Serie 6 wasmachine WGG244ZMFG", desc="gekocht in 2021"):
    return Listing(source="2ememain", listing_id=f"m{i}", url=f"https://www.2ememain.be/v/a/b/m{i}-x", title=title,
                   description=desc, price_eur=price, price_type=PRICE_FIXED, location="Jette", distance_km=10.0,
                   category_id=563)


def service_for(root):
    app = app_for(root)
    src, tg = FakeSource(), FakeTG()
    clock = [NOW]
    notifier = Notifier(app.store, app.cfg, tg, "42", now=lambda: clock[0])
    svc = Service(app.cfg, app.table, app.store, notifier, {"tweedehands": src}, tg=tg, chat_id="42",
                  now=lambda: clock[0], dealer=app.dealer, phone=PhoneAssistant(app))
    return svc, src, tg, clock


# ------------------------------------------------------------------ good deals sent by the bot itself


async def test_first_search_shows_the_best_then_only_new_deals(root):
    svc, src, tg, clock = service_for(root)
    src.batches = [[ad(1, 200)], [ad(1, 200), ad(2, 250), ad(3, 900)], [ad(1, 200), ad(2, 250), ad(3, 900)]]
    await svc.run_once("tweedehands")
    assert any("1 bon deal" in t and "m1-x" in t for t in tg.texts())
    tg.sent.clear()
    clock[0] += timedelta(hours=5)
    await svc.run_once("tweedehands")
    assert len(tg.sent) == 1 and "m2-x" in tg.texts()[0]  # neither the known nor the expensive one
    clock[0] += timedelta(hours=5)
    await svc.run_once("tweedehands")
    assert len(tg.sent) == 1


async def test_cap_per_run_and_no_late_repeat(root):
    svc, src, tg, clock = service_for(root)
    svc.cfg.alerts.max_per_run = 2
    many = [ad(i, 200 + i) for i in range(1, 6)]
    src.batches = [[ad(9, 900)], many, many]
    for _ in range(3):
        await svc.run_once("tweedehands")
        clock[0] += timedelta(hours=5)
    deals = [t for t in tg.texts() if "Voir l'annonce" in t]
    assert len(deals) == 2
    assert sum("3 autres bons deals : /deals" in t for t in tg.texts()) == 1


def test_deal_message_content_and_limit(root):
    app = app_for(root)
    c = app.evaluate(ad(1, 200, title="Bosch wasmachine WGG244ZMFG <b> & " + "x" * 900))
    html = Alert(KIND_NEW, c).html()
    assert len(html) <= CAPTION_MAX
    assert html.startswith("<b>Bon deal : Bosch Lave-linge, 200 €</b>\n") and "\nAnnée : " in html
    assert "Jette, 10 km" in html and "<code>Hallo" in html and "&lt;b&gt;" in html
    assert html.count("<b>") == html.count("</b>") == 1 and html.endswith("</a>")


# ------------------------------------------------------------------ what the person sends


def test_search_screenshot_is_split_into_cards():
    boxes = [B("150 €", 0.04, 0.40), B("Bosch droogkast", 0.04, 0.43), B("Gent, VLG 40 km", 0.04, 0.46),
             B("40 e", 0.52, 0.40), B("Vélo", 0.52, 0.43), B("Jette, BRU 3km", 0.52, 0.46)]
    cards = split_cards(boxes)
    assert [(c["title"], c["price"]) for c in cards] == [("Bosch droogkast", 150), ("Vélo", 40)]


@pytest.mark.parametrize("price", ["300 €", "300", "300 ∈"])
def test_single_listing_price(price):
    d = single_listing([B("Lave-linge Bosch Serie 6"), B(price), B("Description")])
    assert d["price"] == 300 and d["title"] == "Lave-linge Bosch Serie 6"


def test_plate_numbers_are_not_prices():
    assert single_listing([B("E-Nr WAN28K93"), B("230V"), B("2300 W"), B("FD 9805")])["price"] is None


@pytest.mark.parametrize("raw,clean", [("bouwjaar 202l", "bouwjaar 2021"), ("2O21", "2021"), ("WAN2021l", "WAN2021l"),
                                       ("2018", "2018")])
def test_years_read_with_letters(raw, clean):
    assert clean_ocr(raw) == clean


async def test_plate_with_price_in_caption(root):
    boxes = [B("E-Nr. WAN28K93/21"), B("FD 9805 00123")]
    a = PhoneAssistant(app_for(root, boxes))
    assert "Année : 2018" in await a.analyse_image(b"x") and "Ajoute le prix" in await a.analyse_image(b"x")
    assert "Bon deal" in await a.analyse_image(b"x", "200")


async def test_images_without_a_machine_or_without_photo_reading(root):
    assert await PhoneAssistant(app_for(root, [B("Vélo"), B("50 €")])).analyse_image(b"x") == NOTHING
    assert await PhoneAssistant(app_for(root)).analyse_image(b"x") == NO_PHOTO


def test_text_and_links(root):
    a = PhoneAssistant(app_for(root))
    out = a.analyse_text("Sèche-linge Miele TWC 220 WP pompe à chaleur\n450 €\nacheté 2022")
    assert "Bon deal" in out and "450 €" in out
    assert a.analyse_text("https://www.facebook.com/marketplace/item/123/") == ASK_CAPTURE
    assert a.analyse_text("Vélo 50 €") == NOTHING


async def test_only_the_owner_gets_an_answer(root):
    svc, _, tg, _ = service_for(root)
    await svc.handle_update(upd(1, "Bosch lave-linge WAN28K93 200 €", chat=666))
    assert tg.sent == []
    await svc.handle_update(upd(2, "Bosch lave-linge WAN28K93 200 €"))
    assert len(tg.sent) == 1
    await svc.handle_update(upd(3, "/deals velo"))
    assert "Types possibles" in tg.texts()[-1]


async def test_download_errors_never_carry_the_token():
    def handler(request):
        if request.url.path.endswith("/getFile"):
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "photos/1.jpg", "file_size": 3}})
        raise httpx.ConnectError(f"cannot reach {request.url}")

    tg = TelegramClient("123:SECRET", client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(TelegramError) as e:
        await tg.download("abc")
    assert "SECRET" not in str(e.value)
    assert e.value.__cause__ is None
