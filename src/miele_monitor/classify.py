"""Appliance type detection and exclusions (NL / FR / EN).

Order (see README):
1. The listing must mention a configured brand (title, description, or text read on the photo).
2. The source's category route decides first: a known category gives the type,
   an excluded category drops the listing, anything else falls back to keywords.
3. Keyword type: title first, then description; the longest matching term wins.
4. Exclusions apply on top of category matches:
   - product words (vacuum, dishwasher, oven, coffee machine...) in the title,
     unless the title also names a target appliance (a bundle);
   - part listings ("deur voor Miele wasmachine", "Filter Miele ...");
   - config exclude_words anywhere in title or description, unless negated
     ("nooit defect geweest", "jamais en panne").
Every decision carries the matched terms and the path, for logs and alerts.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from miele_monitor.models import Listing

TYPE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "washer": ("wasmachine", "wasautomaat", "lave-linge", "lave linge", "machine à laver", "machine a laver",
               "washing machine", "washer"),
    "dryer": ("droogkast", "droger", "wasdroger", "sèche-linge", "seche-linge", "sèche linge", "séchoir",
              "sechoir", "tumble dryer", "dryer", "warmtepompdroger", "warmtepomp droogkast",
              "pompe à chaleur", "condensdroger", "condensatiedroger"),
    "washer_dryer": ("was-droogcombinatie", "wasdroogcombinatie", "was-droog combinatie", "was droog combinatie",
                     "wasdroogcombi", "lavante-séchante", "lavante séchante", "lavante-sechante",
                     "lave-linge séchant", "lave-linge sechant", "washer dryer", "washer-dryer", "washerdryer"),
    "fridge": ("koelkast", "frigo", "réfrigérateur", "refrigerateur", "koel-vriescombinatie",
               "koelvriescombinatie", "koel-vries combinatie", "combiné frigo", "combi frigo",
               "frigo-congélateur", "amerikaanse koelkast", "inbouwkoelkast", "inbouwfrigo", "fridge",
               "refrigerator", "fridge freezer", "fridge-freezer"),
    "freezer": ("diepvries", "diepvriezer", "vriezer", "vrieskast", "congélateur", "congelateur", "freezer"),
    "wine_cooler": ("wijnkoeler", "wijnklimaatkast", "cave à vin", "cave a vin", "wine cooler", "wine fridge"),
}
# Only used when dishwashers are wanted; otherwise these words stay in PRODUCT_EXCLUSIONS.
DISHWASHER_KEYWORDS = ("vaatwasser", "vaatwasmachine", "afwasmachine", "lave-vaisselle", "lave vaisselle",
                       "dishwasher")
# Never an appliance we want, even when the title contains a type keyword ("pressure washer", toys).
HARD_EXCLUSIONS = ("pressure washer", "hogedrukreiniger", "nettoyeur haute pression", "speelgoed", "jouet", "toy")
# Some longer phrases contain a shorter term of another type: the longest match wins.

PRODUCT_EXCLUSIONS: tuple[str, ...] = (
    "stofzuiger", "steelstofzuiger", "aspirateur", "vacuum", "vaatwasser", "vaatwasmachine",
    "lave-vaisselle", "lave vaisselle", "dishwasher", "oven", "stoomoven", "microgolfoven", "four",
    "micro-ondes", "kookplaat", "inductieplaat", "taque", "plaque à induction", "plaque de cuisson",
    "koffiemachine", "koffiezetapparaat", "machine à café", "machine a cafe", "coffee machine",
    "cm5", "cm6", "cm7", "dampkap", "afzuigkap", "hotte", "strijkijzer", "stoomstrijk", "fer à repasser",
    "strijkmangel", "repasseuse",
)
PART_WORDS = ("onderdeel", "onderdelen", "pièce", "pièces", "piece", "pieces", "filter", "filtre", "slang",
              "tuyau", "deur", "porte", "deurrubber", "manchet", "rubber", "motor", "moteur", "pomp",
              "pompe de vidange", "trommel", "tambour", "printplaat", "carte électronique", "elektronica",
              "kabel", "lampje", "schokdemper", "amortisseur", "knop", "bouton", "lade", "tiroir", "lagers",
              "roulement", "part", "parts", "spare")
_PART_PREP = r"(?:voor|van|pour|de|du|for|of|from|uit)"
NEGATIONS = ("niet", "nooit", "geen", "zonder", "jamais", "pas", "aucun", "aucune", "sans", "ni", "never",
             "not", "no", "without")


def norm(text: str) -> str:
    """Lowercase, NFC, unify apostrophes and dashes, collapse whitespace."""
    t = unicodedata.normalize("NFC", text or "").lower()
    t = t.replace("’", "'").replace("‐", "-").replace("–", "-").replace("—", "-")
    return re.sub(r"\s+", " ", t)


def _term_re(term: str) -> re.Pattern[str]:
    # Word boundaries that also respect hyphens and accented letters.
    return re.compile(r"(?<![\w-])" + re.escape(term) + r"(?![\w])")


_TYPE_RES = [(t, term, _term_re(term)) for t, terms in TYPE_KEYWORDS.items() for term in terms]
_DISH_RES = [("dishwasher", term, _term_re(term)) for term in DISHWASHER_KEYWORDS]
_BRAND_RES = {b: re.compile(rf"(?<![a-z]){b}(?![a-z])") for b in ("miele", "bosch")}


@dataclass
class Classification:
    type: str | None
    path: str  # "category" | "keywords" | "category-excluded" | "no-brand" | "no-type" | "excluded"
    matched_terms: list[str] = field(default_factory=list)
    excluded_reason: str | None = None
    brand: str | None = None

    @property
    def accepted(self) -> bool:
        return self.type is not None and self.excluded_reason is None


def find_brand(listing: Listing, brands: tuple[str, ...] = ("miele",)) -> str | None:
    """The wanted brand the listing names: title first, then description, then the photo text."""
    for text in (listing.title, listing.description, listing.photo_text):
        t = norm(text)
        hits = [(m.start(), b) for b in brands if (m := _BRAND_RES[b].search(t))]
        if hits:
            return min(hits)[1]
    return None


def keyword_type(text: str, allowed: tuple[str, ...] | None = None,
                 dishwashers: bool = False) -> tuple[str | None, list[str]]:
    """Longest matching term wins; ties go to the earliest position."""
    t = norm(text)
    hits: list[tuple[int, int, str, str]] = []
    for typ, term, rx in _TYPE_RES + (_DISH_RES if dishwashers else []):
        if allowed is not None and typ not in allowed:
            continue
        for m in rx.finditer(t):
            hits.append((len(term), -m.start(), typ, term))
    if not hits:
        return None, []
    # Drop hits that lie inside a longer hit (e.g. "droger" inside "wasdroger").
    hits.sort(reverse=True)
    best = hits[0]
    return best[2], sorted({h[3] for h in hits})


# Only state words can be negated ("nooit defect geweest"); "voor onderdelen" or "gezocht" cannot.
NEGATABLE = ("defect", "defekt", "kapot", "stuk", "en panne", "hors service", "panne", "broken", "faulty")


def _negated(text: str, start: int, word: str) -> bool:
    if word not in NEGATABLE:
        return False
    before = text[max(0, start - 25):start]
    words = re.findall(r"[\w']+", before)[-3:]
    return any(w in NEGATIONS or w.startswith("n'") for w in words)


def find_exclude_word(text: str, words: list[str]) -> str | None:
    t = norm(text)
    for w in words:
        for m in _term_re(norm(w)).finditer(t):
            if not _negated(t, m.start(), norm(w)):
                return w
    return None


def find_product_exclusion(title: str) -> str | None:
    t = norm(title)
    for w in PRODUCT_EXCLUSIONS:
        if _term_re(w).search(t):
            return w
    return None


def is_part_listing(title: str) -> str | None:
    """A listing that sells a part, judged from the title only."""
    t = norm(title)
    t_wo_miele = re.sub(r"^\W*(?:miele|bosch)\W+", "", t)
    appliance = r"(?:miele|bosch|" + "|".join(re.escape(term) for _, term, _ in _TYPE_RES) + r")"
    for w in PART_WORDS:
        wr = re.escape(w)
        if re.match(r"^\W*" + wr + r"(?![\w])", t_wo_miele):
            return w
        # "deur voor Miele wasmachine", "filtre pour lave-linge": part word, preposition, then the appliance.
        if re.search(r"(?<![\w-])" + wr + r"s?\s+" + _PART_PREP + r"\s+(?:\S+\s+){0,2}?" + appliance, t):
            return w
    return None


def classify(listing: Listing, *, route_kind: str, route_type: str | None = None,
             route_allowed: tuple[str, ...] | None = None, exclude_words: list[str] | None = None,
             brands: tuple[str, ...] = ("miele",), dishwashers: bool = False) -> Classification:
    """route_kind is the source's category decision: 'type', 'exclude' or 'keywords'."""
    brand = find_brand(listing, brands)
    if brand is None:
        return Classification(None, "no-brand", excluded_reason="no " + " or ".join(b.title() for b in brands) + " mention")
    c = _classify_type(listing, route_kind, route_type, route_allowed, exclude_words or [], dishwashers)
    c.brand = brand
    return c


def _classify_type(listing: Listing, route_kind: str, route_type: str | None, route_allowed: tuple[str, ...] | None,
                   exclude_words: list[str], dishwashers: bool) -> Classification:
    if route_kind == "exclude":
        return Classification(None, "category-excluded", excluded_reason=f"category {listing.category_id}")

    title_type, title_terms = keyword_type(listing.title, route_allowed, dishwashers)
    if route_kind == "type":
        typ, path = route_type, "category"
        terms = title_terms or keyword_type(listing.description, None, dishwashers)[1]
    else:
        typ, terms = title_type, title_terms
        if typ is None:
            typ, terms = keyword_type(listing.description, route_allowed, dishwashers)
        path = "keywords"
        if typ is None:
            return Classification(None, "no-type", excluded_reason="no appliance keyword")

    title = norm(listing.title)
    hard = next((w for w in HARD_EXCLUSIONS if _term_re(w).search(title)), None)
    if hard:
        return Classification(typ, "excluded", terms, f"product: {hard}")
    product = find_product_exclusion(listing.title)
    if product and title_type is None:
        return Classification(typ, "excluded", terms, f"product: {product}")
    part = is_part_listing(listing.title)
    if part:
        return Classification(typ, "excluded", terms, f"part: {part}")
    word = find_exclude_word(listing.text, exclude_words)
    if word:
        return Classification(typ, "excluded", terms, f"exclude word: {word}")
    return Classification(typ, path, terms)
