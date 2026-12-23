"""Alert content: kind, year label, seller question, EPREL link, HTML caption and plain text."""

from __future__ import annotations

import re
from dataclasses import dataclass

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
               "freezer": "Freezer", "wine_cooler": "Wine cooler",
               "dishwasher": "Dishwasher"}

SELLER_QUESTION = {
    "nl": "Hallo, van welk bouwjaar is het toestel? Kunt u een foto sturen van het typeplaatje?",
    "fr": "Bonjour, de quelle année date l'appareil ? Pourriez-vous envoyer une photo de la plaque signalétique ?",
}

# EPREL public site. Verified pattern: a product page is
# https://eprel.ec.europa.eu/screen/product/washingmachines2019/<registration_number>, and the group page
# https://eprel.ec.europa.eu/screen/product/washingmachines2019 has a search box. A search URL taking a
# model identifier is NOT verified, so alerts link the group page and print the model code to paste.
EPREL_HOME = "https://eprel.ec.europa.eu"
EPREL_GROUP_URL = "https://eprel.ec.europa.eu/screen/product/{group}"


@dataclass(frozen=True)
class EprelGroup:
    slug: str
    verified: bool


EPREL_GROUPS: dict[str, EprelGroup] = {
    "washer": EprelGroup("washingmachines2019", True),
    "washer_dryer": EprelGroup("washingmachines2019", True),  # as instructed; washer-dryers may have their own group
    # TODO(verify): slugs below are unverified; while verified=False the alert links EPREL_HOME instead.
    "dryer": EprelGroup("tumbledriers", False),
    "fridge": EprelGroup("refrigeratingappliances2019", False),
    "freezer": EprelGroup("refrigeratingappliances2019", False),
    "wine_cooler": EprelGroup("refrigeratingappliances2019", False),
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


def eprel_link(appliance_type: str | None) -> str:
    """The product group page where the model code can be searched; EPREL home if unverified."""
    g = EPREL_GROUPS.get(appliance_type or "")
    return EPREL_GROUP_URL.format(group=g.slug) if g and g.verified else EPREL_HOME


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
    note: str | None = None  # e.g. "now within your price limit"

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
        if c.classification.brand:
            what = f"{c.classification.brand.title()} {what.lower()}"
        if y and y.model_code:
            what += f" · {y.model_code}"
        p = price_text(x.price_eur, x.price_type)
        if self.old_price is not None and x.price_eur is not None:
            p += f" (was € {self.old_price:,.0f})".replace(",", ".")
        if self.deal_pct is not None:
            p += f" · {self.deal_pct:.0f}% of median"
        if self.note and self.note != "rescan":
            p += f" · {self.note}"
        year = "Year: " + (y.label(self.min_year) if y else "unknown")
        if y and y.range_known and y.status != CONFIRMED:
            lo, hi = y.range_min, y.range_max
            year += f" [{lo or '?'}-{hi or 'now'}{', look-alike photos' if y.range_from_photo else ''}]"
        where = x.location or "location unknown"
        if x.distance_km is not None:
            where += f" · {x.distance_km:.0f} km"
        lines = [(head, True), (what, False), (p, False), (year, False), (where, False)]
        if c.deal and c.deal.pct_of_new is not None:
            d = c.deal
            kind = "new price" if d.new and d.new.exact else "price of a similar new model"
            t = f"{d.pct_of_new:.0f}% of the {kind}"
            t += (f", median of {d.comparable_count} similar listings € {d.comparable_median:.0f}"
                  if d.comparable_median is not None else f", only {d.comparable_count} similar listings")
            lines.insert(3, ({"good": "Good deal: ", "good_unconfirmed": "Possible good deal: "}.get(d.rating, "") + t, False))
        if c.specs and c.specs.to_check:
            lines.append(("To check: " + ", ".join(c.specs.to_check), False))
        return lines

    def _extras(self) -> tuple[str | None, str | None]:
        """Seller question for unknown years; EPREL page for an unverified model code."""
        y = self.candidate.year
        question = SELLER_QUESTION[detect_language(self.listing.text)] if self.unknown_year else None
        eprel = None
        if y and y.model_code and not y.model_verified and not y.legacy:
            eprel = eprel_link(self.candidate.classification.type)
        return question, eprel

    def html(self, limit: int = CAPTION_MAX) -> str:
        """HTML within `limit` characters. The title shrinks first, then the seller question goes."""
        x = self.listing
        head = "\n".join(f"<b>{esc(t)}</b>" if bold else esc(t) for t, bold in self._lines())
        question, eprel = self._extras()
        tail = []
        if eprel:
            code = self.candidate.year.model_code if self.candidate.year else ""
            tail.append(f'<a href="{esc(eprel)}">EPREL</a>: search <code>{esc(code)}</code>, check on-market start date')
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
            code = self.candidate.year.model_code if self.candidate.year else ""
            out.append(f"EPREL: {eprel} (search {code})")
        out.append(x.url)
        return "\n".join(out)

