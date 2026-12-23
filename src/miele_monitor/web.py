"""Local server for the browser add-on, and the sorted list of deals.

The add-on sends the listings that are already displayed in the person's own browser; this server never
contacts Facebook. Every request needs the token stored in data/web_token (created on first start).

POST /api/evaluate  {"listings": [{id, url, title, price, location, description}]} -> stickers
POST /api/photo     {"listing": {...}, "image": "<base64>"} -> sticker, after reading the photo locally
GET  /              the list (sign in once with /?token=...)

Browsers keep spare idle connections open, so each connection has its own thread; the work itself runs one
request at a time behind a lock (one SQLite connection).
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import logging
import os
import re
import secrets
import threading
from datetime import date, datetime, timedelta, timezone
from html import escape
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from miele_monitor.alerts import SELLER_QUESTION, detect_language
from miele_monitor.classify import keyword_type, norm
from miele_monitor.config import Config
from miele_monitor.deals import Dealer, load_prices
from miele_monitor.models import PRICE_FIXED, PRICE_FREE, PRICE_UNKNOWN, Listing
from miele_monitor.monitor import knowledge, listing_from_row, restore_photo_info
from miele_monitor.photos import PhotoError, PhotoReader, load_engine
from miele_monitor.pipeline import Candidate, apply_year, evaluate, rate
from miele_monitor.store import Store
from miele_monitor.year import TOO_OLD, ModelTable

log = logging.getLogger(__name__)

SOURCE = "facebook"
MAX_BODY = 12_000_000
MAX_LISTINGS = 100
COOKIE = "dealsscrap"
TYPE_FR = {"washer": "Lave-linge", "dryer": "Sèche-linge", "washer_dryer": "Lave-linge séchant",
           "dishwasher": "Lave-vaisselle", "fridge": "Frigo", "freezer": "Congélateur", "wine_cooler": "Cave à vin"}
OTHER_BRANDS = re.compile(r"\b(samsung|lg|siemens|aeg|whirlpool|beko|electrolux|zanussi|indesit|candy|hoover|haier|"
                          r"bauknecht|neff|hisense|sharp|brandt|ariston|hotpoint|gorenje|smeg|asko|v-?zug|grundig|"
                          r"bluesky|proline|faure|vedette|thomson|valberg|liebherr|exquisit|laden)\b")
_PRICE = re.compile(r"\d[\d\s.,  ]*")


def parse_price(text: Any) -> tuple[float | None, str]:
    """'150 €', '€1,200', '1.250 €', 'Gratuit'."""
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        return (float(text), PRICE_FIXED) if text >= 0 else (None, PRICE_UNKNOWN)
    t = norm(text if isinstance(text, str) else "")
    if re.search(r"\b(gratuit|free|gratis)\b", t):
        return 0.0, PRICE_FREE
    m = _PRICE.search(t)
    if not m:
        return None, PRICE_UNKNOWN
    raw = re.sub(r"[\s  ]", "", m.group(0)).rstrip(".,")
    raw = re.sub(r"[.,](?=\d{3}(?:\D|$))", "", raw).replace(",", ".")
    try:
        return float(raw), PRICE_FIXED
    except ValueError:
        return None, PRICE_UNKNOWN


def parse_payload(d: Any) -> Listing | None:
    """One listing from the add-on. Everything is untrusted text from a web page."""
    if not isinstance(d, dict):
        return None
    lid = str(d.get("id") or "")
    if not re.fullmatch(r"\d{5,25}", lid):
        return None

    def s(key: str, n: int) -> str:
        v = d.get(key)
        return v.strip()[:n] if isinstance(v, str) else ""

    location = s("location", 120)
    km = re.search(r"(\d{1,4})\s*km\b", location)
    price, ptype = parse_price(d.get("price"))
    return Listing(source=SOURCE, listing_id=lid, url=f"https://www.facebook.com/marketplace/item/{lid}/",
                   title=s("title", 300), description=s("description", 4000), price_eur=price, price_type=ptype,
                   location=re.sub(r"\s*·?\s*\d+\s*km\s*$", "", location),
                   distance_km=float(km.group(1)) if km else None)


_DROP_FR = [("part:", "Pièce détachée"), ("exclude word:", "En panne ou recherche"), ("product:", "Autre produit"),
            ("too old", "Trop vieux"), ("distance", "Trop loin"), ("spec: top loader", "Chargement par le haut"),
            ("spec: not a heat pump", "Pas une pompe à chaleur"), ("spec: free-standing", "Pose libre"),
            ("spec:", "Trop grand"), ("price", "Prix hors limites"), ("type", "Type non cherché")]


def drop_fr(reason: str) -> str:
    return next((fr for prefix, fr in _DROP_FR if reason.startswith(prefix)), "Écarté")


def sticker(c: Candidate, needs_photo: bool = False) -> dict[str, Any]:
    """What the add-on shows on a listing."""
    x, y = c.listing, c.year
    out: dict[str, Any] = {"id": x.listing_id, "show": True, "needs_photo": needs_photo, "question": None}
    if y is None:
        out |= {"rating": "excluded", "year": "", "label": drop_fr(c.dropped or ""), "details": []}
        return out
    details = []
    if c.dropped and not c.dropped.startswith("price not a deal"):
        rating, label = "excluded", drop_fr(c.dropped)
    else:
        rating = c.deal.rating if c.deal else "no_price"
        label = c.deal.label_fr() if c.deal else "Prix inconnu"
        details += c.deal.details_fr() if c.deal else []
        details += c.specs.to_check if c.specs else []
    if y.model_code:
        details.append(f"modèle {y.model_code}")
    if y.range_from_photo:
        details.append("année estimée par ressemblance avec d'autres photos")
    if risk := _RISK.search(norm(x.text)):
        details.append(f"prudence : « {risk.group(0)} » dans l'annonce")
    exact = y.range_min is not None and y.range_min == y.range_max
    if rating != "excluded":
        lang = detect_language(x.text)
        offer = offer_price(c)
        if offer:
            out["question"] = OFFER[lang].format(p=offer) + ("" if exact else YEAR_ASK[lang])
        elif not exact:
            out["question"] = SELLER_QUESTION[lang]
    out |= {"rating": rating, "year": y.range_label(), "label": label, "details": details}
    return out


# Signs of a scam or of a sale without seeing the machine.
_RISK = re.compile(r"acompte|voorschot|western union|paysafe|carte cadeau|alleen verzend\w*|enkel verzend\w*|"
                   r"livraison uniquement|envoi uniquement|payer d'avance|vooraf betalen|whatsapp")
OFFER = {"fr": "Bonjour, l'appareil est-il toujours disponible ? Je peux venir le chercher et payer {p} €.",
         "nl": "Hallo, is het toestel nog beschikbaar? Ik kan het komen ophalen en {p} € betalen."}
YEAR_ASK = {"fr": " De quelle année date-t-il, et pourriez-vous envoyer une photo de la plaque signalétique ?",
            "nl": " Van welk bouwjaar is het, en kunt u een foto van het typeplaatje sturen?"}
NEW_FOR = timedelta(hours=24)


def offer_price(c: Candidate) -> int | None:
    """Opening offer for negotiation: 15 % under the asking price, never above the good-deal limit."""
    p, d = c.listing.price_eur, c.deal
    if p is None or p <= 1 or d is None:
        return None
    return int(5 * (min(0.85 * p, d.good_up_to or p) // 5)) or None


HIDDEN = {"show": False, "needs_photo": False}


class App:
    """Evaluation logic behind the HTTP handler (tested without a socket)."""

    def __init__(self, cfg: Config, table: ModelTable, store: Store, photos: PhotoReader | None = None,
                 dealer: Dealer | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.cfg, self.table, self.store, self.photos, self.now = cfg, table, store, photos, now
        self.dealer = dealer or Dealer(load_prices(), store, cfg.deals, cfg.requirements.dishwasher_built_in_only)

    def _today(self) -> date:
        return self.now().astimezone(ZoneInfo(self.cfg.timezone)).date()

    def _brandless_appliance(self, x: Listing) -> bool:
        """'Machine à laver' without any brand: the photo may show it."""
        dish = bool(self.cfg.categories.get("dishwasher"))
        return keyword_type(x.title, None, dish)[0] is not None and not OTHER_BRANDS.search(norm(x.text))

    def evaluate(self, x: Listing) -> Candidate:
        c = evaluate(x, self.cfg, knowledge(self.store, self.table), self._today())
        return rate(c, self.dealer, self.now(), self.cfg.alerts.only_deals)

    def _save(self, c: Candidate) -> None:
        x, y = c.listing, c.year
        self.store.upsert_listing(
            source=x.source, listing_id=x.listing_id, url=x.url, title=x.title, type_=c.classification.type,
            model_code=y.model_code if y else None, year_status=y.status if y else None,
            year_value=y.year if y else None, year_reason=y.reason if y else None, price_eur=x.price_eur,
            price_type=x.price_type, location=x.location, distance_km=x.distance_km, now=self.now(),
            description=x.description, drop_reason=c.dropped, brand=c.classification.brand)

    def one(self, x: Listing) -> dict[str, Any]:
        row = self.store.row(*x.key)
        if row is not None and len(row["description"] or "") > len(x.description):
            x.description = row["description"]  # read earlier on the listing's own page
        checked = restore_photo_info(self.store, x)
        c = self.evaluate(x)
        if c.classification.path == "no-brand":
            if self.photos and self._brandless_appliance(x):
                return {"id": x.listing_id, "show": False, "needs_photo": True}
            return {"id": x.listing_id, **HIDDEN}
        if c.classification.path == "no-type":
            return {"id": x.listing_id, **HIDDEN}
        if c.classification.accepted:
            self._save(c)
        seen = datetime.fromisoformat(row["first_seen"]) if row is not None else self.now()
        needs = bool(self.photos and not checked and c.classification.accepted and c.year
                     and not c.year.range_known and (c.dropped is None or c.dropped.startswith("price")))
        return sticker(c, needs) | {"new": self.now() - seen < NEW_FOR}

    def many(self, body: Any) -> dict[str, Any]:
        items = body.get("listings") if isinstance(body, dict) else None
        if not isinstance(items, list):
            raise ValueError("listings must be a list")
        parsed = [x for x in map(parse_payload, items[:MAX_LISTINGS]) if x]
        return {"results": [self.one(x) for x in parsed]}

    def photo(self, body: Any) -> dict[str, Any]:
        x = parse_payload(body.get("listing")) if isinstance(body, dict) else None
        raw = body.get("image") if isinstance(body, dict) else None
        if x is None or not isinstance(raw, str):
            raise ValueError("listing and image are required")
        if self.photos is None:
            return self.one(x)
        try:
            image = base64.b64decode(raw, validate=True)
            x.photo_text = self.photos.read_text(image)
        except (binascii.Error, PhotoError) as e:
            raise ValueError(f"bad image: {e}") from e
        c = self.evaluate(x)
        if not c.classification.accepted:
            return {"id": x.listing_id, **HIDDEN} if c.year is None else sticker(c)
        if c.year and not c.year.range_known:
            x.photo_range = self.photos.compare(image, c.classification.brand or "", c.classification.type or "")
            apply_year(c, self.cfg, knowledge(self.store, self.table), self._today())
            rate(c, self.dealer, self.now(), self.cfg.alerts.only_deals)
        self._save(c)
        self.store.set_photo_info(*x.key, x.photo_text, *(x.photo_range or (None, None)))
        return sticker(c) | {"new": True}  # a photo is only read once, right after the first sight

    def listing_page(self, query: dict[str, list[str]]) -> str:
        want_type = (query.get("type") or [""])[0]
        only_good = (query.get("tout") or [""])[0] != "1"
        rows = []
        for r in self.store.listed(self.now() - timedelta(days=30)):
            if want_type and r["type"] != want_type:
                continue
            c = evaluate(listing_from_row(r), self.cfg, knowledge(self.store, self.table), self._today())
            if not c.passes or c.year is None or c.year.status == TOO_OLD:
                continue
            rate(c, self.dealer, self.now())
            if c.deal and (c.deal.is_good or not only_good):
                rows.append((c, r))
        rows.sort(key=lambda t: t[0].deal.sort_key)
        return render_list(rows, want_type, only_good, self.cfg)


CSS = """
:root{color-scheme:light dark;--bg:#f6f7f5;--fg:#1c2320;--mut:#5d6963;--line:#d9dedb;--card:#fff}
@media(prefers-color-scheme:dark){:root{--bg:#151917;--fg:#e8ecea;--mut:#9aa6a0;--line:#2f3733;--card:#1d2320}}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.5 system-ui,sans-serif}
main{max-width:60rem;margin:auto;padding:1.5rem 1rem}h1{font-size:1.4rem;margin:0 0 .75rem}
nav a{display:inline-block;color:inherit;margin:0 .9rem .5rem 0}nav a[aria-current]{font-weight:700}
article{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:.8rem 1rem;margin:.7rem 0}
article a{color:inherit;font-weight:600}.top{display:flex;gap:.6rem;flex-wrap:wrap;align-items:center}
.price{font-size:1.15rem;font-weight:700;font-variant-numeric:tabular-nums}.mut{color:var(--mut);font-size:.9rem}
.tag{border-radius:4px;padding:.05rem .5rem;font-size:.85rem;font-weight:600;color:#fff;background:#59635e}
.good{background:#1c7a43}.good_unconfirmed{background:#2b6a86}.fair{background:#8a6410}.high{background:#a33a2c}
"""


def render_list(rows: list[tuple[Candidate, Any]], want_type: str, only_good: bool, cfg: Config) -> str:
    def link(label: str, typ: str, tout: bool) -> str:
        cur = ' aria-current="page"' if typ == want_type and tout == (not only_good) else ""
        return f'<a href="/?type={typ}{"&amp;tout=1" if tout else ""}"{cur}>{escape(label)}</a>'

    nav = "".join(link(lb, t, not only_good) for lb, t in
                  [("Tout", "")] + [(TYPE_FR[t], t) for t in cfg.enabled_types()])
    nav += "<br>" + link("Bons deals", want_type, False) + link("Toutes les annonces", want_type, True)
    items = []
    for c, r in rows:
        x, y, d = c.listing, c.year, c.deal
        href = x.url if x.url.startswith("https://") else "#"
        price = "gratuit" if x.price_eur == 0 else f"{x.price_eur:.0f} €" if x.price_eur is not None else "sans prix"
        where = " · ".join(filter(None, [x.location, f"{x.distance_km:.0f} km" if x.distance_km is not None else "",
                                         "Facebook" if x.source == SOURCE else "2ememain",
                                         "vu le " + datetime.fromisoformat(r["last_seen"]).strftime("%d/%m")]))
        info = d.details_fr() + (c.specs.to_check if c.specs else []) + (
            [f"modèle {y.model_code}"] if y.model_code else [])
        items.append(
            f'<article><div class="top"><span class="price">{escape(price)}</span>'
            f'<span class="tag {d.rating}">{escape(d.label_fr())}</span><span class="tag">{escape(y.range_label())}</span>'
            f'</div><a href="{escape(href)}" target="_blank" rel="noreferrer">{escape(x.title)}</a>'
            f'<div>{escape(", ".join(info))}</div><div class="mut">{escape(where)}</div></article>')
    body = "".join(items) or "<p>Aucune annonce pour ce filtre.</p>"
    return (f'<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8"><meta name="viewport" '
            f'content="width=device-width,initial-scale=1"><title>DealsScrap</title><style>{CSS}</style></head>'
            f'<body><main><h1>{len(rows)} annonces</h1><nav>{nav}</nav>{body}</main></body></html>')


def load_token(data_dir: Path) -> str:
    p = data_dir / "web_token"
    if p.exists():
        return p.read_text(encoding="utf-8").strip()
    data_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(24)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token)
    return token


def make_handler(app: App, token: str) -> type[BaseHTTPRequestHandler]:
    lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        timeout = 15
        server_version = "dealsscrap"
        sys_version = ""

        def log_message(self, fmt: str, *args: Any) -> None:
            log.debug("web: %s", str(args[1]) if len(args) > 1 else "")  # never the URL: it can hold the token

        def _send(self, code: int, body: str, ctype: str, headers: dict[str, str] | None = None) -> None:
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def _json(self, code: int, obj: Any) -> None:
            self._send(code, json.dumps(obj, ensure_ascii=False), "application/json")

        @staticmethod
        def _ok(given: str) -> bool:
            return hmac.compare_digest(given.encode(), token.encode())

        def do_GET(self) -> None:  # noqa: N802
            u = urlsplit(self.path)
            q = parse_qs(u.query)
            if u.path == "/api/health":
                if self._ok(self.headers.get("X-Token", "")):
                    return self._json(200, {"ok": True, "photos": app.photos is not None})
                return self._json(401, {"error": "bad token"})
            if u.path != "/":
                return self._send(404, "introuvable", "text/plain")
            if self._ok((q.get("token") or [""])[0]):
                return self._send(303, "", "text/plain", {
                    "Location": "/", "Set-Cookie": f"{COOKIE}={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=31536000"})
            try:
                cookie = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
            except Exception:  # noqa: BLE001 - malformed cookie header
                cookie = None
            if cookie is None or not self._ok(cookie.value):
                return self._send(401, "Ouvre la liste depuis l'addon, ou avec /?token=...", "text/plain")
            with lock:
                page = app.listing_page(q)
            self._send(200, page, "text/html")

        def do_POST(self) -> None:  # noqa: N802
            # A custom header cannot be sent cross-site without CORS approval, which this server never gives.
            if not self._ok(self.headers.get("X-Token", "")):
                return self._json(401, {"error": "bad token"})
            route = {"/api/evaluate": app.many, "/api/photo": app.photo}.get(urlsplit(self.path).path)
            if route is None:
                return self._json(404, {"error": "not found"})
            length = self.headers.get("Content-Length", "")
            if not length.isdigit() or int(length) > MAX_BODY:
                return self._json(413, {"error": "body too large"})
            try:
                body = json.loads(self.rfile.read(int(length)))
                with lock:
                    result = route(body)
                return self._json(200, result)
            except ValueError as e:
                return self._json(400, {"error": str(e)[:200]})
            except Exception:  # noqa: BLE001 - one bad listing must not stop the server
                log.exception("web request failed")
                return self._json(500, {"error": "internal error"})

    return Handler


def serve(cfg: Config, table: ModelTable) -> int:
    store = Store(cfg.data_dir / "monitor.db", shared_threads=True)
    engine = load_engine(cfg.photos)
    app = App(cfg, table, store, PhotoReader(engine, store, cfg.photos) if engine else None)
    httpd = ThreadingHTTPServer((cfg.web.host, cfg.web.port), make_handler(app, load_token(cfg.data_dir)))
    log.info("add-on server on http://%s:%d, token in %s", cfg.web.host, cfg.web.port, cfg.data_dir / "web_token")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        store.close()
    return 0
