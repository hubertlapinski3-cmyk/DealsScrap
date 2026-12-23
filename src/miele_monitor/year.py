"""Manufacture year evidence from listing text and model codes.

Statuses:
  confirmed  an explicit manufacture / model year >= min_year ("bouwjaar 2021")
  likely     strong indirect evidence: a purchase year >= min_year, a relative age,
             a bare year in the title, or a model whose sourced year_min >= min_year,
             or a model code plus recency signals
  unknown    no usable evidence
  too_old    explicit evidence of a year below min_year (manufacture or purchase year,
             relative age, or a sourced model year_max)

Rules and limits:
- Years tied to warranty ("garantie tot 2027") or later than the current year are ignored.
- A purchase year never confirms: a machine bought in year X may be built earlier. It can
  still prove too_old, since manufacture <= purchase.
- Conflicting evidence of the same strength resolves to the newer year: a missed deal costs
  more than one extra alert, and the alert shows the reason.
- Recency signals (TwinDos, PowerWash, Miele@home, new A-G label with kWh/100 cycles...)
  never raise a listing to likely on their own; only together with a model code match.
  The new EU label exists since 1 March 2021, but older models still on sale were
  relabelled, so it shows the model was sold in 2021, not that a unit was built after 2019.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Protocol

import yaml

from miele_monitor.classify import norm

CONFIRMED = "confirmed"
LIKELY = "likely"
UNKNOWN = "unknown"
TOO_OLD = "too_old"

_YEAR = re.compile(r"(?<![\d.,/-])(20[0-4]\d)(?![\d])")
MANUFACTURE_CTX = re.compile(
    r"(bouwjaar|bouwj\.?|fabricagejaar|productiejaar|productie ?datum|modeljaar|model ?jaar|"
    r"année de fabrication|annee de fabrication|année de construction|date de fabrication|fabriqué en|"
    r"fabrique en|fabriquée en|année du modèle|modèle de l'année|modèle|"
    r"built in|built|manufactured in|manufactured|year of manufacture|model year|made in)\s*:?\s*(?:in|en)?\s*$"
)
PURCHASE_CTX = re.compile(
    r"(gekocht|aangekocht|aankoop|aankoopdatum|aangeschaft|gekocht in|achat|acheté|achete|achetée|achetee|"
    r"acquis|bought|purchased|purchase)\b[^.!?\n]{0,20}$"
)
GENERIC_CTX = re.compile(r"(?:\b(van|uit|sinds|jaar|année|annee|de|depuis|du|from|since|year)|-)\s*:?\s*$")
MONTH_CTX = re.compile(
    r"\b(jan\w*|feb\w*|f[ée]v\w*|ma(a)?rt|mars|apr\w*|avr\w*|mei|mai|jun\w*|juin|jul\w*|juil\w*|aug\w*|"
    r"ao[uû]t|sep\w*|okt\w*|oct\w*|nov\w*|dec\w*|d[ée]c\w*)\.?\s*$"
)
WARRANTY_CTX = re.compile(
    r"(garantie|warranty|guarantee|waarborg|geldig|valable|valid)[^.!?\n]{0,25}$"
)

_NUMBER_WORDS = {
    "een": 1, "één": 1, "twee": 2, "drie": 3, "vier": 4, "vijf": 5, "zes": 6, "zeven": 7, "acht": 8,
    "un": 1, "une": 1, "deux": 2, "trois": 3, "quatre": 4, "cinq": 5, "six": 6, "sept": 7, "huit": 8,
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "seven": 7, "eight": 8,
}
_N = r"(\d{1,2}|" + "|".join(_NUMBER_WORDS) + r")"
AGE_PATTERNS = [
    re.compile(_N + r"\s*(?:jaar|jr)\s*(?:oud|jong|gebruikt|in gebruik)"),
    re.compile(r"(?:pas|slechts|amper|maar)\s+" + _N + r"\s*(?:jaar|jr)\b"),
    re.compile(r"(?:âgée?|agée?|age) de\s+" + _N + r"\s*ans?\b"),
    re.compile(r"\b(?:a|à peine|seulement|que)\s+" + _N + r"\s*ans?\b(?!\s*de garantie)"),
    re.compile(_N + r"\s*ans?\s*(?:d'utilisation|d'usage|d'âge|d'age)"),
    re.compile(_N + r"[ -]years?[ -]old"),
    re.compile(r"(?:only|just)\s+" + _N + r"\s*years?\b"),
]

RECENCY_SIGNALS: dict[str, re.Pattern[str]] = {
    "TwinDos": re.compile(r"twin ?dos"),
    "PowerWash": re.compile(r"power ?wash"),
    "QuickPowerWash": re.compile(r"quick ?power ?wash"),
    "SteamCare": re.compile(r"steam ?care|steamfinish|steam finish"),
    "Miele@home": re.compile(r"miele ?@ ?home|miele@home"),
    "WiFiConn@ct": re.compile(r"wi-?fi ?conn@?ct|wifi"),
    "app": re.compile(r"\b(app|miele app|via de app|via l'app)\b"),
}
NEW_LABEL = re.compile(r"(kwh ?/ ?100 ?(cycli|cycles|cyclus|programmes|wascycli)|"
                       r"(klasse|classe|class|label|energieklasse|classe énergétique)\s*:?\s*[a-g]\b(?!\s*\+))")

# Miele model codes. Spaces and hyphens are allowed inside, e.g. "WWD 320", "TCF 620-WP", "KFN 4795 DD".
_WASHER_PFX = ("WWB WWC WWK WWF WTI WWD WWE WWG WWH WWI WWJ WWR WWV WCA WCB WCD WCE WCG WCI WCR WSA WSB WSD WSG WSI WSR WED WEG "
               "WEI WER WEA WEB WEF WKB WKF WKG WKH WKR WTD WTH WTR WTW WDB WDD WMV WMF WMG WMH").split()
_DRYER_PFX = ("TWA TCC TCL TEC TEH TEL TCA TCB TCD TCE TCF TCH TCJ TCR TWB TWC TWD TWF TWH TWJ TWL TWR TWV TEA TEB TED TEF TKB TKG "
              "TKR TMB TMG TMV TSA TSB TSD TSF TSL").split()
_COLD_PFX = "KFN KF KD KS KI KM K FN FNS F".split()

_MODEL_RES: list[tuple[str, re.Pattern[str]]] = [
    ("laundry", re.compile(r"\b(" + "|".join(_WASHER_PFX + _DRYER_PFX) + r")[ -]?(\d{3})(?:[ -]?(WPS|WP|CH|SC|WCS|XL))?\b", re.I)),
    ("dish", re.compile(r"\b(G)[ -]?([1-7]\d{3})(?!\d)", re.I)),
    ("w2", re.compile(r"\b(WQ|TQ)[ -]?([12]\d{3})(?!\d)", re.I)),
    ("cold", re.compile(r"\b(" + "|".join(_COLD_PFX) + r")[ -]?(\d{4,5})(?:[ -]?(-1|D|DD|WS|ED|CS|SN|C|S|E|G|I)(?:[ -]?(ED/CS|ED|CS|WS))?)?\b", re.I)),
]


# Bosch E-Nr: two or three letters, then a digit and at least four more characters ("WAN28K93", "SMS46CW01E",
# "WGG244ZMFG"). The short form ("WAN28") must be written in capitals, or Dutch "was 10 kg" would match.
_BOSCH_LONG = re.compile(r"\b((?:W[A-Z]{2}|S[MBPC][A-Z])[ ]?\d[A-Z0-9]{4,8})(?![A-Z0-9])", re.I)
_BOSCH_SHORT = re.compile(r"\b((?:W[A-Z]{2}|S[MBPC][A-Z])\d[A-Z0-9]{1,3})(?![A-Za-z0-9])")


def code_brand(code: str) -> str:
    """Brand from the shape of a normalised code. Miele laundry codes are 3 letters and exactly 3 digits
    (WWD320); Bosch codes share the letters but are longer (WTW87680) or cut short (WAN28)."""
    if re.fullmatch(r"(W[A-Z]{2}|S[MBPC][A-Z])\d[A-Z0-9]{1,8}", code) and not re.fullmatch(r"[A-Z]{3}\d{3}", code):
        return "bosch"
    return "miele"


def _bosch_codes(text: str) -> list[tuple[int, str]]:
    out = []
    for rx in (_BOSCH_LONG, _BOSCH_SHORT):
        for m in rx.finditer(text):
            code = m.group(1).upper().replace(" ", "")
            if sum(ch.isdigit() for ch in code) >= 2 and not any(code in c for _, c in out):
                out.append((m.start(), code))
    return out


def extract_model_codes(text: str) -> list[str]:
    """Normalised codes ('WWD320', 'KFN4795DD', 'WAN28K93'), in order of appearance, deduplicated.
    Bosch codes are read only when the text names Bosch, Miele codes unless it names only Bosch."""
    t = norm(text)
    bosch, miele = "bosch" in t, "miele" in t
    found: list[tuple[int, str]] = _bosch_codes(text) if bosch and not miele else []
    for _kind, rx in _MODEL_RES if miele or not bosch else []:
        for m in rx.finditer(text or ""):
            code = "".join(g for g in m.groups()[:2] if g).upper().replace(" ", "").replace("-", "")
            found.append((m.start(), code))
    out: list[str] = []
    for _, c in sorted(found):
        if c not in out:
            out.append(c)
    return out


@dataclass
class ModelEntry:
    pattern: str  # exact code ("WWD320") or prefix with "*" ("WWD*")
    type: str | None
    year_min: int | None
    year_max: int | None
    source_url: str | None
    verified: bool
    note: str = ""
    brand: str = "miele"
    # Sourced but indirect (catalogue comparison, third-party table): gives a likely range, never "confirmed".
    estimate_min: int | None = None
    estimate_max: int | None = None

    def matches(self, code: str) -> bool:
        if self.brand != code_brand(code):
            return False
        p = self.pattern.upper().replace(" ", "")
        return code.startswith(p[:-1]) if p.endswith("*") else code == p


@dataclass
class ModelTable:
    entries: list[ModelEntry] = field(default_factory=list)

    def lookup(self, code: str) -> ModelEntry | None:
        """Exact match first, then the longest prefix pattern."""
        exact = [e for e in self.entries if not e.pattern.endswith("*") and e.matches(code)]
        if exact:
            return exact[0]
        prefix = sorted((e for e in self.entries if e.pattern.endswith("*") and e.matches(code)),
                        key=lambda e: -len(e.pattern))
        return prefix[0] if prefix else None


class ModelTableError(ValueError):
    pass


def parse_model_table(raw: Any) -> ModelTable:
    if not isinstance(raw, dict) or not isinstance(raw.get("models"), list):
        raise ModelTableError("models.yaml must have a top-level 'models' list")
    entries: list[ModelEntry] = []
    for i, m in enumerate(raw["models"]):
        if not isinstance(m, dict) or not isinstance(m.get("pattern"), str):
            raise ModelTableError(f"models[{i}] needs a 'pattern'")
        verified = m.get("verified")
        if not isinstance(verified, bool):
            raise ModelTableError(f"models[{i}] ({m['pattern']}): 'verified' must be true or false")
        src = m.get("source_url")
        ymin, ymax = m.get("year_min"), m.get("year_max")
        if verified and not (isinstance(src, str) and src.startswith("https://")):
            raise ModelTableError(f"models[{i}] ({m['pattern']}): verified entries need an https source_url")
        if not verified and (ymin is not None or ymax is not None):
            raise ModelTableError(f"models[{i}] ({m['pattern']}): unverified entries must have null years")
        for y in (ymin, ymax):
            if y is not None and not (isinstance(y, int) and 1990 <= y <= 2100):
                raise ModelTableError(f"models[{i}] ({m['pattern']}): bad year {y!r}")
        emin, emax = m.get("estimate_min"), m.get("estimate_max")
        for y in (emin, emax):
            if y is not None and not (isinstance(y, int) and 1990 <= y <= 2100):
                raise ModelTableError(f"models[{i}] ({m['pattern']}): bad estimate {y!r}")
        if (emin or emax) and not (isinstance(src, str) and src.startswith("https://")):
            raise ModelTableError(f"models[{i}] ({m['pattern']}): estimates need an https source_url")
        brand = m.get("brand", "miele")
        if brand not in ("miele", "bosch"):
            raise ModelTableError(f"models[{i}] ({m['pattern']}): unknown brand {brand!r}")
        entries.append(ModelEntry(m["pattern"], m.get("type"), ymin, ymax, src, verified, str(m.get("note", "")),
                                  brand, emin, emax))
    return ModelTable(entries)


def load_model_table(path: str | Path = "models.yaml") -> ModelTable:
    with Path(path).open(encoding="utf-8") as fh:
        return parse_model_table(yaml.safe_load(fh))



# ---------------------------------------------------------------- legacy generation

LAUNDRY_TYPES = ("washer", "dryer", "washer_dryer")
# Pre-W1/T1 codes: W, T (or WT for washer-dryers), optional space, exactly 4 digits, optional suffix
# ("W 3241", "T 8861 WP", "WT 2780").
_LEGACY_CODE = re.compile(r"(?<![\w@])(WT|[WT]) ?(\d{4})(?![\d])(?:[ -]?(WPS|WP|WCS|CH|SC|C|XL|EcoComfort))?", re.I)
_LEGACY_NAME = re.compile(r"\b(novotronic|softtronic|navitronic)\b", re.I)


def legacy_generation(text: str) -> str | None:
    """'W3241', 'Novotronic' ... when the text names a pre-W1/T1 laundry appliance."""
    m = _LEGACY_CODE.search(text or "")
    if m:
        return (m.group(1) + m.group(2)).upper()
    n = _LEGACY_NAME.search(text or "")
    return n.group(1).capitalize() if n else None


# ---------------------------------------------------------------- model knowledge

BUILT, BOUGHT, AGE = "built", "bought", "age"


@dataclass(frozen=True)
class Observation:
    model_code: str
    year: int
    kind: str  # built | bought | age
    source: str
    listing_id: str


class EvidenceSource(Protocol):
    def observations(self, model_code: str) -> list[Observation]: ...


class MemoryEvidence:
    """In-memory evidence (dry-run and tests); store.Store implements the same interface in SQLite."""

    def __init__(self) -> None:
        self.rows: list[Observation] = []

    def add(self, obs: Observation) -> bool:
        if any((r.model_code, r.source, r.listing_id, r.kind, r.year) ==
               (obs.model_code, obs.source, obs.listing_id, obs.kind, obs.year) for r in self.rows):
            return False
        self.rows.append(obs)
        return True

    def observations(self, model_code: str) -> list[Observation]:
        return [r for r in self.rows if r.model_code == model_code]


@dataclass
class ModelKnowledge:
    """Everything known about model codes, by precedence: Telegram overrides, verified
    models.yaml entries, then evidence mined from other listings."""

    table: ModelTable = field(default_factory=ModelTable)
    overrides: dict[str, tuple[int | None, int | None]] = field(default_factory=dict)
    evidence: EvidenceSource | None = None

    def verified_range(self, code: str) -> tuple[int | None, int | None, str] | None:
        if code in self.overrides:
            lo, hi = self.overrides[code]
            return lo, hi, "manual"
        e = self.table.lookup(code)
        if e and e.verified:
            return e.year_min, e.year_max, "models.yaml"
        return None

    def estimate(self, code: str) -> tuple[int | None, int | None] | None:
        """Sourced but indirect range from models.yaml."""
        hits = [e for e in self.table.entries if (e.estimate_min or e.estimate_max) and e.matches(code)]
        if not hits:
            return None
        best = max(hits, key=lambda e: len(e.pattern))
        return best.estimate_min, best.estimate_max

    def from_evidence(self, code: str, min_year: int, exclude: tuple[str, str] | None) -> tuple[str, int, str] | None:
        if self.evidence is None:
            return None
        obs = [o for o in self.evidence.observations(code) if (o.source, o.listing_id) != exclude]
        built = {}  # one observation per listing, the newest
        bought_old = False
        for o in obs:
            key = (o.source, o.listing_id)
            if o.kind in (BUILT, AGE):
                built[key] = max(built.get(key, o.year), o.year)
            elif o.kind == BOUGHT and o.year < min_year:
                bought_old = True  # that unit was built before min_year: contradicts "all >= min_year"
        years = list(built.values())
        if len(years) >= 2 and all(y >= min_year for y in years) and not bought_old:
            return LIKELY, min(years), f"seen as built {min(years)} in {len(years)} listings"
        if len(years) == 1 and years[0] < min_year:
            return TOO_OLD, years[0], f"seen as built {years[0]} in 1 listing"
        return None


@dataclass
class YearResult:
    status: str
    year: int | None = None
    reason: str = ""
    model_code: str | None = None
    signals: list[str] = field(default_factory=list)
    model_verified: bool = False  # model code has a manual or sourced year range
    observation: tuple[int, str] | None = None  # (year, kind) from this listing's text, for evidence mining
    legacy: bool = False
    range_min: int | None = None  # best known build-year range, for stickers and the list
    range_max: int | None = None
    range_from_photo: bool = False

    @property
    def range_known(self) -> bool:
        return self.range_min is not None or self.range_max is not None

    def range_label(self) -> str:
        """French label for stickers: '2021', '2018 à 2021', '2019 ou après', '2017 ou avant'."""
        lo, hi = self.range_min, self.range_max
        if lo is not None and hi is not None:
            return str(lo) if lo == hi else f"{lo} à {hi}"
        if lo is not None:
            return f"{lo} ou après"
        if hi is not None:
            return f"{hi} ou avant"
        return "année inconnue"

    def label(self, min_year: int) -> str:
        if self.status == CONFIRMED:
            return f"confirmed {self.year}"
        if self.status == LIKELY:
            return f"likely {max(self.year or min_year, min_year)}+ ({self.reason})"
        if self.status == TOO_OLD:
            return f"too old ({self.reason})"
        return "unknown" + (f" (model {self.model_code})" if self.model_code else "")


@dataclass
class _Evidence:
    strength: int  # 3 manufacture, 2 purchase/generic/age, 1 bare title year
    year: int
    reason: str
    kind: str | None  # built | bought | age | None (not recorded as evidence)


# Bosch / BSH rating plate: "FD 9805" is year 98 + 20 = 2018, month 05. 40 to 99 belong to 1960-2019.
_FD = re.compile(r"\bfd[ .:nr°-]{0,5}(\d{2})(0[1-9]|1[0-2])(?=\d{0,6}\b)")


def _fd_evidence(text: str, current_year: int) -> list[_Evidence]:
    out = []
    for m in _FD.finditer(text):
        yy = int(m.group(1))
        y = (2000 if yy < 40 else 1900) + yy + 20
        if y <= current_year:
            out.append(_Evidence(3, y, f"FD {m.group(1)}{m.group(2)}", BUILT))
    return out


# Names Bosch had replaced by "Serie 2/4/6/8" by its 2018 catalogues.
_BOSCH_OLD_NAME = re.compile(r"\b(maxx|classixx|exxcel|avantixx|logixx)\b")
BOSCH_OLD_NAME_MAX = 2017


def _year_evidence(text: str, current_year: int, in_title: bool) -> list[_Evidence]:
    out: list[_Evidence] = []
    for m in _YEAR.finditer(text):
        y = int(m.group(1))
        if y < 2000 or y > current_year:
            continue
        before = text[max(0, m.start() - 40):m.start()]
        if WARRANTY_CTX.search(before):
            continue
        if MANUFACTURE_CTX.search(before):
            out.append(_Evidence(3, y, f"built {y}", BUILT))
        elif PURCHASE_CTX.search(before):
            out.append(_Evidence(2, y, f"bought {y}", BOUGHT))
        elif MONTH_CTX.search(before) or GENERIC_CTX.search(before):
            # "uit 2020" may be a purchase year: recorded as an upper bound only.
            out.append(_Evidence(2, y, f"'{(before[-12:] + m.group(1)).strip()}'", BOUGHT))
        elif in_title:
            out.append(_Evidence(1, y, f"year {y} in title", None))
    return out


def _age_evidence(text: str, ref_year: int) -> list[_Evidence]:
    out: list[_Evidence] = []
    for rx in AGE_PATTERNS:
        for m in rx.finditer(text):
            before = text[max(0, m.start() - 30):m.start()]
            if WARRANTY_CTX.search(before) or "garantie" in text[m.end():m.end() + 15]:
                continue
            raw = m.group(1)
            age = int(raw) if raw.isdigit() else _NUMBER_WORDS.get(raw)
            if age is None or age > 40:
                continue
            out.append(_Evidence(2, ref_year - age, f"{age} years old", AGE))
    return out


def detect_year(title: str, description: str, **kw: Any) -> YearResult:
    """Year status plus the best known build-year range."""
    know = kw.get("models")
    know = know if isinstance(know, ModelKnowledge) else ModelKnowledge(know or ModelTable())
    kw["models"] = know
    res = _detect_status(title, description, **kw)
    _set_range(res, know, f"{title}\n{description}")
    return res


def _set_range(res: YearResult, know: ModelKnowledge, text: str) -> None:
    lo = hi = None
    if res.model_code and not res.legacy:
        rng = know.verified_range(res.model_code)
        if rng:
            lo, hi = rng[0], rng[1]
        elif est := know.estimate(res.model_code):
            lo, hi = est
    t = norm(text)
    if "bosch" in t and _BOSCH_OLD_NAME.search(t):
        hi = min(hi or BOSCH_OLD_NAME_MAX, BOSCH_OLD_NAME_MAX)
    if res.observation:
        year, kind = res.observation
        if kind == BUILT:
            lo = hi = year
        elif kind == AGE:
            lo, hi = max(lo or 0, year - 1), year
        else:  # bought: built that year at the latest, usually shortly before
            lo, hi = max(lo or 0, year - 1), year
        if lo > hi:  # the text contradicts the model table: trust the text
            lo = hi
    elif res.status in (LIKELY, TOO_OLD) and res.year and not res.reason.startswith("model"):
        lo, hi = (res.year, hi) if res.status == LIKELY else (lo, res.year)
        if lo and hi and lo > hi:
            lo = hi
    res.range_min, res.range_max = lo, hi


def _detect_status(
    title: str,
    description: str,
    *,
    min_year: int,
    today: date,
    posted: date | None = None,
    models: ModelTable | ModelKnowledge | None = None,
    appliance_type: str | None = None,
    legacy_too_old: bool = True,
    listing_key: tuple[str, str] | None = None,
) -> YearResult:
    """Order: explicit text evidence, legacy generation (laundry only), manual / sourced model
    years, evidence from other listings, recency signals with a verified model, unknown."""
    know = models if isinstance(models, ModelKnowledge) else ModelKnowledge(models or ModelTable())
    t_title, t_desc = norm(title), norm(description)
    full = f"{t_title}\n{t_desc}"
    ref_year = (posted or today).year

    ev = _year_evidence(t_title, today.year, True) + _year_evidence(t_desc, today.year, False)
    ev += _age_evidence(full, ref_year)
    is_bosch, is_miele = "bosch" in full, "miele" in full
    if is_bosch:
        ev += _fd_evidence(full, today.year)

    raw_text = f"{title}\n{description}"
    codes = extract_model_codes(raw_text)
    code = codes[0] if codes else None
    rng = None
    for c in codes:
        rng = know.verified_range(c)
        if rng:
            code = c
            break
    signals = [name for name, rx in RECENCY_SIGNALS.items() if rx.search(full)]
    if NEW_LABEL.search(full):
        signals.append("new A-G energy label")

    # The strongest text observation of this listing, for evidence mining.
    obs = None
    recordable = [e for e in ev if e.kind]
    if recordable:
        best_obs = max(recordable, key=lambda e: (e.strength, e.kind != BOUGHT, e.year))
        obs = (best_obs.year, best_obs.kind)

    def result(status: str, year: int | None, reason: str, legacy: bool = False) -> YearResult:
        return YearResult(status, year, reason, code, signals, rng is not None, obs, legacy)

    top = max((e.strength for e in ev), default=0)
    if top == 3:
        newest = max((e for e in ev if e.strength == 3), key=lambda e: e.year)
        return result(CONFIRMED if newest.year >= min_year else TOO_OLD, newest.year, newest.reason)

    if legacy_too_old and appliance_type in LAUNDRY_TYPES and (is_miele or not is_bosch):
        legacy = legacy_generation(raw_text)
        if legacy:
            if code is None and legacy[-4:].isdigit():
                code = legacy
            return result(TOO_OLD, None, "legacy generation (pre-W1/T1)", legacy=True)

    if ev:
        best = [e for e in ev if e.strength == top]
        newest = max(best, key=lambda e: e.year)
        if newest.year < min_year:
            return result(TOO_OLD, newest.year, newest.reason)
        return result(LIKELY, newest.year, newest.reason)

    if rng:
        lo, hi, origin = rng
        if lo is not None and lo >= min_year:
            return result(LIKELY, lo, f"model {code} from {lo}" + (" (manual)" if origin == "manual" else ""))
        if hi is not None and hi < min_year:
            return result(TOO_OLD, hi, f"model {code} until {hi}" + (" (manual)" if origin == "manual" else ""))

    for c in codes:
        found = know.from_evidence(c, min_year, listing_key)
        if found:
            code = c
            return result(found[0], found[1], found[2])

    if not rng:
        for c in codes:
            est = know.estimate(c)
            if est and est[0] is not None and est[0] >= min_year:
                code = c
                return result(LIKELY, est[0], f"model {c} estimated from {est[0]}")
            if est and est[1] is not None and est[1] < min_year:
                code = c
                return result(TOO_OLD, est[1], f"model {c} estimated until {est[1]}")
    if is_bosch and BOSCH_OLD_NAME_MAX < min_year and (m := _BOSCH_OLD_NAME.search(full)):
        return result(TOO_OLD, BOSCH_OLD_NAME_MAX, f"old Bosch range ({m.group(1)})")

    if rng and signals:
        # A verified model whose range straddles min_year, plus recency signals.
        return result(LIKELY, None, f"model {code} + {', '.join(signals[:3])}")
    return result(UNKNOWN, None, "")
