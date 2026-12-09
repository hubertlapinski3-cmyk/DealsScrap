"""Alert content: kind, year label, seller question, EPREL link, HTML caption and plain text."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote

from miele_monitor.classify import norm
from miele_monitor.models import PRICE_BID_FROM, PRICE_FREE
from miele_monitor.notify import CAPTION_MAX, MESSAGE_MAX, esc, truncate_html_safe
from miele_monitor.pipeline import Candidate
from miele_monitor.year import CONFIRMED, LIKELY, UNKNOWN

KIND_NEW = "NEW"
KIND_DROP = "PRICE DROP"
KIND_DEAL = "DEAL"

SOURCE_TAGS = {"2ememain": "2ememain", "facebook": "FB"}
TYPE_LABELS = {"washer": "Washer", "dryer": "Dryer", "washer_dryer": "Washer-dryer", "fridge": "Fridge",
               "freezer": "Freezer", "wine_cooler": "Wine cooler"}

SELLER_QUESTION = {
    "nl": "Hallo, van welk bouwjaar is het toestel? Kunt u een foto sturen van het typeplaatje?",
    "fr": "Bonjour, de quelle année date l'appareil ? Pourriez-vous envoyer une photo de la plaque signalétique ?",
}

# EPREL public product search, one product group per appliance type.
# TODO(verify): this URL format could not be checked from the build environment (EPREL refuses
# automated requests there). Open one link in a browser; if it does not show the search result,
# fix EPREL_SEARCH_URL and EPREL_PRODUCT_GROUPS. tests/test_alerts.py pins the current format.
EPREL_SEARCH_URL = "https://eprel.ec.europa.eu/screen/product/{group}?modelIdentifier={model}"
EPREL_PRODUCT_GROUPS = {
    "washer": "washingmachines2019",
    "washer_dryer": "washerdriers2019",
    "dryer": "tumbledriers",
    "fridge": "refrigeratingappliances2019",
    "freezer": "refrigeratingappliances2019",
    "wine_cooler": "refrigeratingappliances2019",
}

_FR = ("le", "la", "les", "et", "très", "tres", "est", "avec", "pour", "une", "état", "etat", "vendre", "bon",
       "fonctionne", "parfait", "machine", "à", "sèche", "lave", "frigo", "congélateur", "acheté", "prix", "cause")
_NL = ("het", "een", "en", "met", "voor", "is", "goede", "staat", "werkt", "nog", "wasmachine", "droogkast",
       "koelkast", "te", "koop", "zeer", "perfect", "gekocht", "prijs", "ophalen", "jaar")


def detect_language(text: str) -> str:
    words = re.findall(r"[^\W\d_]+", norm(text))
    fr = sum(w in _FR for w in words)
    nl = sum(w in _NL for w in words)
    return "fr" if fr > nl else "nl"


def eprel_link(model_code: str, appliance_type: str | None) -> str:
    group = EPREL_PRODUCT_GROUPS.get(appliance_type or "", "washingmachines2019")
    return EPREL_SEARCH_URL.format(group=group, model=quote(model_code))


def price_text(price: float | None, price_type: str) -> str:
    if price_type == PRICE_FREE:
        return "free"
    if price is None:
        return "price on request"
    p = f"€ {price:,.0f}".replace(",", ".")
    return f"bid from {p}" if price_type == PRICE_BID_FROM else p


@dataclass
class Alert:
    kind: str
    candidate: Candidate
    old_price: float | None = None
    deal_pct: float | None = None
    min_year: int = 2019

    @property
    def listing(self):  # noqa: ANN201
        return self.candidate.listing

    @property
    def unknown_year(self) -> bool:
        return self.candidate.year is None or self.candidate.year.status == UNKNOWN

    @property
    def sort_key(self) -> int:
        """confirmed and likely first, unknown last."""
        status = self.candidate.year.status if self.candidate.year else UNKNOWN
        return {CONFIRMED: 0, LIKELY: 1}.get(status, 2)

    def _lines(self) -> list[tuple[str, bool]]:
        x, c = self.listing, self.candidate
        y = c.year
        head = ("[?] " if self.unknown_year else "") + f"[{self.kind}] {SOURCE_TAGS.get(x.source, x.source)}"
        what = TYPE_LABELS.get(c.classification.type or "", c.classification.type or "?")
        if y and y.model_code:
            what += f" · {y.model_code}"
        p = price_text(x.price_eur, x.price_type)
        if self.old_price is not None and x.price_eur is not None:
            p += f" (was € {self.old_price:,.0f})".replace(",", ".")
        if self.deal_pct is not None:
            p += f" · {self.deal_pct:.0f}% of median"
        year = "Year: " + (y.label(self.min_year) if y else "unknown")
        where = x.location or "location unknown"
        if x.distance_km is not None:
            where += f" · {x.distance_km:.0f} km"
        return [(head, True), (what, False), (p, False), (year, False), (where, False)]

    def _extras(self) -> tuple[str | None, str | None]:
        y = self.candidate.year
        question = SELLER_QUESTION[detect_language(self.listing.text)] if self.unknown_year else None
        eprel = None
        if y and y.model_code and not y.model_verified and not y.legacy:
            eprel = eprel_link(y.model_code, self.candidate.classification.type)
        return question, eprel

    def html(self, limit: int = CAPTION_MAX) -> str:
        """HTML within `limit` characters. The title shrinks first, then the seller question goes."""
        x = self.listing
        head = "\n".join(f"<b>{esc(t)}</b>" if bold else esc(t) for t, bold in self._lines())
        question, eprel = self._extras()
        tail = []
        if eprel:
            tail.append(f'<a href="{esc(eprel)}">EPREL: check on-market date</a>')
        tail.append(f'<a href="{esc(x.url)}">open listing</a>')
        q = f"Ask the seller:\n<code>{esc(question)}</code>" if question else ""
        fixed = len(head) + sum(len(t) + 1 for t in tail) + 2
        if q and fixed + len(q) + 1 + 40 > limit:
            q = ""
        budget = limit - fixed - (len(q) + 1 if q else 0)
        title = truncate_html_safe(x.title, max(0, min(budget, 200)))
        parts = [head]
        if title:
            parts.append(esc(title))
        if q:
            parts.append(q)
        parts += tail
        return "\n".join(parts)[:limit]

    def text(self) -> str:
        x = self.listing
        question, eprel = self._extras()
        t = x.title if len(x.title) <= 120 else x.title[:119] + "…"
        out = [s for s, _ in self._lines()] + [t]
        if question:
            out.append(f"Ask the seller: {question}")
        if eprel:
            out.append(f"EPREL: {eprel}")
        out.append(x.url)
        return "\n".join(out)


def digest_html(alerts: list[Alert], limit: int = MESSAGE_MAX) -> list[str]:
    """Unknown-year alerts batched into as few messages as fit."""
    blocks = []
    for a in alerts:
        x = a.listing
        what = TYPE_LABELS.get(a.candidate.classification.type or "", "?")
        line = (f"• {esc(what)} · {esc(price_text(x.price_eur, x.price_type))} · {esc(x.location)}"
                + (f" {x.distance_km:.0f} km" if x.distance_km is not None else "")
                + f'\n  <a href="{esc(x.url)}">{esc(truncate_html_safe(x.title, 80))}</a>')
        blocks.append(line)
    header = f"<b>[?] Unknown-year digest: {len(alerts)} listing{'s' if len(alerts) != 1 else ''}</b>"
    messages, cur = [], header
    for b in blocks:
        if len(cur) + len(b) + 1 > limit:
            messages.append(cur)
            cur = header + " (cont.)"
        cur += "\n" + b
    messages.append(cur)
    return messages
