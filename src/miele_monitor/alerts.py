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


OFFER = {"fr": "Bonjour, l'appareil est-il toujours disponible ? Je peux venir le chercher et payer {p} €.",
         "nl": "Hallo, is het toestel nog beschikbaar? Ik kan het komen ophalen en {p} € betalen."}
YEAR_ASK = {"fr": " De quelle année date-t-il, et pourriez-vous envoyer une photo de la plaque signalétique ?",
            "nl": " Van welk bouwjaar is het, en kunt u een foto van het typeplaatje sturen?"}


def offer_price(c: Candidate) -> int | None:
    """Opening offer for negotiation: 15 % under the asking price, never above the good-deal limit."""
    p, d = c.listing.price_eur, c.deal
    if p is None or p <= 1 or d is None:
        return None
    return int(5 * (min(0.85 * p, d.good_up_to or p) // 5)) or None


def seller_message(c: Candidate) -> str | None:
    """Ready-to-copy message in the seller's language: an offer, and the build year when it is not exact."""
    y = c.year
    exact = y is not None and y.range_min is not None and y.range_min == y.range_max
    lang = detect_language(c.listing.text)
    offer = offer_price(c)
    if offer:
        return OFFER[lang].format(p=offer) + ("" if exact else YEAR_ASK[lang])
    return None if exact else SELLER_QUESTION[lang]


TYPE_FR = {"washer": "Lave-linge", "dryer": "Sèche-linge", "washer_dryer": "Lave-linge séchant",
           "dishwasher": "Lave-vaisselle", "fridge": "Frigo", "freezer": "Congélateur", "wine_cooler": "Cave à vin"}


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
            lines.insert(3, (("Good deal: " if d.is_good else "") + t, False))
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
        if self.candidate.deal is not None:
            return self._deal_html(limit)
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

    def _deal_html(self, limit: int) -> str:
        """French message for a rated listing: what, price, year, why, where, message for the seller, link."""
        x, c, d, y = self.listing, self.candidate, self.candidate.deal, self.candidate.year
        what = f"{(c.classification.brand or '').title()} {TYPE_FR.get(c.classification.type or '', '')}".strip()
        price = "prix à demander" if x.price_eur is None else "gratuit" if x.price_eur == 0 else f"{x.price_eur:.0f} €"
        if self.old_price is not None:
            price += f" (avant {self.old_price:.0f} €)"
        head = "Baisse de prix" if self.kind == KIND_DROP else d.label_fr()
        lines = [f"<b>{esc(head)} : {esc(what)}, {esc(price)}</b>",
                 "Année : " + esc(y.range_label() if y and y.range_known else "inconnue")]
        if y and y.model_code:
            lines.append(f"Modèle : {esc(y.model_code)}")
        lines += [esc(t) for t in d.details_fr() + (c.specs.to_check if c.specs else [])]
        where = x.location or "lieu inconnu"
        lines.append(esc(where + (f", {x.distance_km:.0f} km" if x.distance_km is not None else "")))
        link = f'<a href="{esc(x.url)}">Voir l\'annonce</a>'
        msg = seller_message(c)
        ask = f"\nMessage à copier :\n<code>{esc(msg)}</code>" if msg else ""
        fixed = len("\n".join(lines)) + len(link) + len(ask) + 4
        if fixed > limit - 20:
            ask, fixed = "", fixed - len(ask)
        title = truncate_html_safe(x.title, max(0, min(limit - fixed, 200)))
        return "\n".join([lines[0], esc(title), *lines[1:]]) + ask + "\n" + link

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

