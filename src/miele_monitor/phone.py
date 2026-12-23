"""Telegram assistant for the phone: rates what the person sends to their own bot.

Accepts a Marketplace screenshot (search results or one listing), a photo of a machine or its rating plate,
and listing text. Everything is read on this computer. Links are never opened: the bot asks for a
screenshot instead, because fetching Facebook pages automatically is not allowed.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from typing import Any

from miele_monitor.classify import keyword_type, norm
from miele_monitor.models import PRICE_FIXED, PRICE_UNKNOWN, Listing
from miele_monitor.notify import MESSAGE_MAX, TelegramClient, TelegramError, esc
from miele_monitor.photos import PhotoError, TextBox, clean_ocr, pack, match_years
from miele_monitor.pipeline import Candidate, apply_year, rate
from miele_monitor.monitor import knowledge
from miele_monitor.alerts import TYPE_FR
from miele_monitor.web import App, parse_price, sticker
from miele_monitor.year import code_brand, extract_model_codes

log = logging.getLogger(__name__)

SOURCE = "telegram"
ASK_CAPTURE = ("Je n'ouvre pas les liens. Envoie une capture d'écran de l'annonce, ou copie son texte avec le prix.")
NO_PHOTO = "La lecture des photos n'est pas installée sur le serveur : pip install '.[photos]'. Le texte fonctionne."
NOTHING = ("Je ne vois pas de machine Bosch ou Miele. Envoie une capture avec le titre et le prix, "
           "ou une photo nette de la plaque signalétique.")
TYPE_WORDS = {"lave-linge": "washer", "wasmachine": "washer", "seche-linge": "dryer", "sèche-linge": "dryer",
              "droogkast": "dryer", "lave-vaisselle": "dishwasher", "vaatwasser": "dishwasher"}

# "Vilvoorde, VLG · 15 km"; OCR may drop spaces and turn the dot into another sign.
_PLACE = re.compile(r"\d{1,4}\s?km$|,\s?(?:VLG|WAL|BRU|VBR|BXL)\b", re.I)
# The euro sign is often misread, so a price on a card is any short line made of one number.
_CARD_PRICE = re.compile(r"^\D{0,2}(\d{1,3}(?:[ .,]\d{3})+|\d{1,5})(?:[.,]\d{2})?\s?\D{0,2}$")
_TEXT_PRICE = re.compile(r"(?:€|\beur\b)\s?(\d[\d .,]*)|(\d[\d .,]*)\s?(?:€|euros?\b|eur\b)", re.I)
# On a listing page the misread sign must still be a sign, not a letter ("230V" on a plate).
_SIGN_PRICE = re.compile(r"^(\d{1,3}(?:[ .]\d{3})+|\d{2,4})\s?[^\sA-Za-z0-9.,:%/-]$")
_URL = re.compile(r"https?://\S+")
_BADGES = re.compile(r"^(just updated|just listed|mis à jour.*|nouveau|new|vendu|sold|en attente|pending)$", re.I)


def _number(s: str) -> float | None:
    return parse_price(s)[0]


def split_cards(boxes: list[TextBox]) -> list[dict[str, Any]]:
    """Listings of a search results screenshot: photo, then price, title and place in one column."""
    cards = []
    places = [b for b in boxes if _PLACE.search(b.text)]
    for place in places:
        column = [b for b in boxes if abs(b.x - place.x) < 0.04 and place.top - 0.12 < b.top < place.top]
        column.sort(key=lambda b: -b.top)
        if len(column) < 2:
            continue
        title, rest = column[0], column[1:]
        price = next((b for b in rest[:2] if _CARD_PRICE.match(b.text)), None)
        if price is None:
            continue
        left = 0.0 if place.x < 0.4 else 0.48
        right = 0.48 if place.x < 0.4 else 1.0
        above = max((p.bottom for p in places if p.bottom < price.top and abs(p.x - place.x) < 0.04), default=0.0)
        photo = [b.text for b in boxes if left <= b.x < right and above < b.top and b.bottom <= price.top
                 and not _BADGES.match(b.text)]
        cards.append({"title": title.text, "price": _number(_CARD_PRICE.match(price.text).group(1)),
                      "location": place.text, "photo_text": clean_ocr(" ".join(photo)),
                      "crop": (left, above, right, price.top)})
    return cards


def single_listing(boxes: list[TextBox], caption: str = "") -> dict[str, Any]:
    """One listing, a machine or a rating plate: all text counts, the line above the price is the title."""
    texts = [b.text for b in boxes]
    title, price = "", None
    for i, t in enumerate(texts):
        m = _TEXT_PRICE.search(t) or _SIGN_PRICE.match(t)
        if m is None and i and keyword_type(texts[i - 1], None, True)[0]:
            m = re.fullmatch(r"(\d{2,4})", t)  # the sign was not read at all, right under a machine title
        if m and len(t) <= 40:
            price = _number(next(g for g in m.groups() if g))
            title = texts[i - 1] if i else ""
            break
    if caption:
        only_number = re.fullmatch(r"\s*(\d[\d .,]*)\s*", caption)
        m = only_number or _TEXT_PRICE.search(caption)
        if m:
            price = _number(next(g for g in m.groups() if g))
        if not only_number:
            title = f"{caption} {title}".strip()
    return {"title": title, "price": price, "location": "", "photo_text": clean_ocr(" ".join(texts)), "crop": None}


def from_text(text: str) -> dict[str, Any] | None:
    """Pasted listing text; None when it is only a link."""
    clean = _URL.sub(" ", text).strip()
    if len(clean) < 6:
        return None
    m = _TEXT_PRICE.search(clean)
    lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    title = next((ln for ln in lines if not _CARD_PRICE.match(ln)), lines[0])
    return {"title": title, "description": clean, "price": _number(m.group(1) or m.group(2)) if m else None,
            "location": "", "photo_text": "", "crop": None}


def code_type(code: str) -> str:
    """Appliance type from the model code, for a rating plate that does not say it."""
    if code_brand(code) == "bosch":
        if code[0] == "S":
            return "dishwasher"
        if code.startswith(("WT", "WQ", "WR")):
            return "dryer"
        return "washer_dryer" if code.startswith(("WN", "WD", "WV", "WK")) else "washer"
    if code[0] == "G":
        return "dishwasher"
    return "dryer" if code[0] == "T" else "washer_dryer" if code.startswith("WT") else "washer"


def build_listing(d: dict[str, Any]) -> Listing:
    title, photo = d["title"], d["photo_text"]
    text = f"{title}\n{d.get('description', '')}\n{photo}"
    t = norm(text)
    if "bosch" not in t and "miele" not in t and re.search(r"\be-?nr\b|\bfd\W{0,3}\d{4}", t):
        codes = extract_model_codes(f"Bosch {text}")  # a BSH plate cropped below the brand
        if codes:
            photo = f"Bosch {photo}"
            text = f"Bosch {text}"
    if keyword_type(text, None, True)[0] is None:
        codes = extract_model_codes(text)
        if codes and re.search("bosch|miele", norm(text)):
            title = f"{TYPE_FR[code_type(codes[0])]} {title}".strip()
    elif keyword_type(f"{title}\n{d.get('description', '')}", None, True)[0] is None:
        title = f"{title} {TYPE_FR[keyword_type(text, None, True)[0]]}".strip()
    brand = next((b for b in ("bosch", "miele") if b in norm(text)), "")
    if brand and brand not in norm(title):
        title = f"{title} {brand.title()}"
    price = d["price"]
    lid = hashlib.sha1(f"{title}|{price}|{d['location']}".encode()).hexdigest()[:16]
    return Listing(source=SOURCE, listing_id=lid, url="", title=title[:300], description=d.get("description", "")[:4000],
                   price_eur=price, price_type=PRICE_FIXED if price is not None else PRICE_UNKNOWN,
                   location=d["location"], photo_text=photo)


def crop_image(image: bytes, box: tuple[float, float, float, float]) -> bytes | None:
    import io

    from PIL import Image

    im = Image.open(io.BytesIO(image)).convert("RGB")
    x0, y0, x1, y1 = box
    part = im.crop((int(x0 * im.width), int(y0 * im.height), int(x1 * im.width), int(y1 * im.height)))
    if min(part.size) < 100:
        return None  # the photo is cut off at the edge of the screenshot
    out = io.BytesIO()
    part.save(out, "PNG")
    return out.getvalue()


def describe(c: Candidate, number: int | None = None) -> str:
    s = sticker(c)
    x = c.listing
    head = f"{number}. " if number else ""
    price = f"{x.price_eur:.0f} €" if x.price_eur is not None else "prix non lu"
    lines = [f"<b>{esc(head + (x.title or 'Machine'))}</b>, {esc(price)}",
             f"<b>{esc(s['label'])}</b>. Année : {esc(c.year.range_label() if c.year and c.year.range_known else 'inconnue')}"]
    if x.price_eur is None and c.deal and c.deal.new and s["rating"] != "excluded":
        n = c.deal.new
        lines.append(f"{'Prix neuf' if n.exact else 'Modèle neuf équivalent'} : {n.eur:.0f} €")
    if x.price_eur is None:
        lines.append("Ajoute le prix en légende de la photo pour avoir la note.")
    lines += [esc(d) for d in s["details"]]
    if s["question"] and number is None and c.deal and c.deal.is_good:
        lines.append(f"Message à copier :\n<code>{esc(s['question'])}</code>")
    return "\n".join(lines)


class PhoneAssistant:
    def __init__(self, app: App) -> None:
        self.app = app

    # Evaluation touches SQLite and stays in the event loop's thread; only image work goes to a worker thread.
    def _evaluate(self, d: dict[str, Any], vector: list[float] | None = None) -> Candidate:
        app = self.app
        c = app.evaluate(build_listing(d))
        if (vector and app.photos and c.classification.accepted and c.year and not c.year.range_known):
            refs = app.store.photo_refs(c.classification.brand, c.classification.type)
            c.listing.photo_range = match_years(pack(vector), refs, app.photos.cfg)
            apply_year(c, app.cfg, knowledge(app.store, app.table), app._today())
            rate(c, app.dealer, app.now(), app.cfg.alerts.only_deals)
        return c

    async def analyse_image(self, image: bytes, caption: str = "") -> str:
        if self.app.photos is None:
            return NO_PHOTO
        engine = self.app.photos.engine
        try:
            boxes = await asyncio.to_thread(engine.boxes, image)
        except PhotoError as e:
            return f"Image illisible : {esc(e)}"
        cards = split_cards(boxes)
        grid = bool(cards)
        found = []
        for d in cards or [single_listing(boxes, caption)]:
            c = self._evaluate(d)
            if c.classification.accepted and c.year and not c.year.range_known and self.app.store.photo_refs(
                    c.classification.brand, c.classification.type):
                part = await asyncio.to_thread(crop_image, image, d["crop"]) if d["crop"] else image
                if part:
                    c = self._evaluate(d, await asyncio.to_thread(engine.vector, part))
            if c.classification.type is not None and c.classification.path not in ("no-brand", "no-type"):
                found.append(c)
        if not found:
            return NOTHING
        parts = [describe(c, i if grid else None) for i, c in enumerate(found, 1)]
        if grid and len(cards) > len(found):
            n = len(cards) - len(found)
            parts.append(f"{n} autre{'s' if n > 1 else ''} annonce{'s' if n > 1 else ''} sans machine Bosch ou Miele.")
        return join(parts)

    def analyse_text(self, text: str) -> str:
        d = from_text(text)
        if d is None:
            return ASK_CAPTURE
        c = self._evaluate(d)
        if c.classification.type is None or c.classification.path in ("no-brand", "no-type"):
            return NOTHING
        return describe(c)

    def deals(self, args: list[str]) -> str:
        typ = TYPE_WORDS.get(args[0].lower(), "") if args else ""
        if args and not typ:
            return "Types possibles : lave-linge, seche-linge, lave-vaisselle"
        rows = self.app.ranked(typ)
        if not rows:
            return "Aucun bon deal enregistré pour l'instant."
        parts = [f"<b>{len(rows)} bons deals</b>" if len(rows) > 1 else "<b>1 bon deal</b>"]
        for c, _row in rows[:10]:
            x = c.listing
            pct = f", {c.deal.pct_of_new:.0f} % du neuf" if c.deal and c.deal.pct_of_new is not None else ""
            parts.append(f'<a href="{esc(x.url)}">{esc(x.title[:80])}</a>\n{x.price_eur:.0f} €{pct}\n'
                         f"{esc(c.year.range_label() if c.year else '')}, {esc(x.location or 'lieu inconnu')}")
        return join(parts)

    async def handle(self, tg: TelegramClient, msg: dict[str, Any]) -> str | None:
        """Reply to a message from the person's own chat; None leaves it to the other commands."""
        text = msg.get("text")
        if isinstance(text, str):
            words = text.split()
            if words and words[0].split("@")[0].lower() in ("/deals", "/liste"):
                return self.deals(words[1:])
            return None if text.startswith("/") or not text.strip() else self.analyse_text(text)
        file_id = None
        photo, doc = msg.get("photo"), msg.get("document")
        if isinstance(photo, list) and photo and isinstance(photo[-1], dict):
            file_id = photo[-1].get("file_id")  # sizes are listed from small to large
        elif isinstance(doc, dict) and str(doc.get("mime_type", "")).startswith("image/"):
            file_id = doc.get("file_id")
        if not isinstance(file_id, str):
            return None
        try:
            image = await tg.download(file_id)
            return await self.analyse_image(image, str(msg.get("caption") or ""))
        except TelegramError as e:
            log.warning("photo from telegram not downloaded: %s", e)
            return "Je n'ai pas pu télécharger l'image, renvoie-la."


def join(parts: list[str]) -> str:
    """Whole blocks only, so that no HTML tag is cut at Telegram's limit."""
    out = ""
    for p in parts:
        if len(out) + len(p) + 2 > MESSAGE_MAX - 40:
            return out + "\n\nLa suite ne tient pas ici."
        out += ("\n\n" if out else "") + p
    return out
