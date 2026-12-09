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
from typing import Any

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
_WASHER_PFX = ("WWD WWE WWG WWH WWI WWJ WWR WWV WCA WCB WCD WCE WCG WCI WCR WSA WSB WSD WSG WSI WSR WED WEG "
               "WEI WER WEA WEB WEF WKB WKF WKG WKH WKR WTD WTH WTR WTW WDB WDD WMV WMF WMG WMH").split()
_DRYER_PFX = ("TCA TCB TCD TCE TCF TCH TCJ TCR TWB TWC TWD TWF TWH TWJ TWL TWR TWV TEA TEB TED TEF TKB TKG "
              "TKR TMB TMG TMV TSA TSB TSD TSF TSL").split()
_COLD_PFX = "KFN KF KD KS KI KM K FN FNS F".split()

_MODEL_RES: list[tuple[str, re.Pattern[str]]] = [
    ("laundry", re.compile(r"\b(" + "|".join(_WASHER_PFX + _DRYER_PFX) + r")[ -]?(\d{3})(?:[ -]?(WPS|WP|CH|SC|WCS|XL))?\b", re.I)),
    ("cold", re.compile(r"\b(" + "|".join(_COLD_PFX) + r")[ -]?(\d{4,5})(?:[ -]?(-1|D|DD|WS|ED|CS|SN|C|S|E|G|I)(?:[ -]?(ED/CS|ED|CS|WS))?)?\b", re.I)),
]


def extract_model_codes(text: str) -> list[str]:
    """Normalised codes ('WWD320', 'KFN4795DD'), in order of appearance, deduplicated."""
    found: list[tuple[int, str]] = []
    for _kind, rx in _MODEL_RES:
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

    def matches(self, code: str) -> bool:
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
        entries.append(ModelEntry(m["pattern"], m.get("type"), ymin, ymax, src, verified, str(m.get("note", ""))))
    return ModelTable(entries)


def load_model_table(path: str | Path = "models.yaml") -> ModelTable:
    with Path(path).open(encoding="utf-8") as fh:
        return parse_model_table(yaml.safe_load(fh))


@dataclass
class YearResult:
    status: str
    year: int | None = None
    reason: str = ""
    model_code: str | None = None
    signals: list[str] = field(default_factory=list)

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
            out.append(_Evidence(3, y, f"built {y}"))
        elif PURCHASE_CTX.search(before):
            out.append(_Evidence(2, y, f"bought {y}"))
        elif MONTH_CTX.search(before) or GENERIC_CTX.search(before):
            out.append(_Evidence(2, y, f"'{(before[-12:] + m.group(1)).strip()}'"))
        elif in_title:
            out.append(_Evidence(1, y, f"year {y} in title"))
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
            out.append(_Evidence(2, ref_year - age, f"{age} years old"))
    return out


def detect_year(
    title: str,
    description: str,
    *,
    min_year: int,
    today: date,
    posted: date | None = None,
    models: ModelTable | None = None,
) -> YearResult:
    t_title, t_desc = norm(title), norm(description)
    full = f"{t_title}\n{t_desc}"
    current_year = today.year
    ref_year = (posted or today).year

    ev = _year_evidence(t_title, current_year, True) + _year_evidence(t_desc, current_year, False)
    ev += _age_evidence(full, ref_year)

    codes = extract_model_codes(f"{title}\n{description}")
    code = codes[0] if codes else None
    entry = None
    if models:
        for c in codes:
            entry = models.lookup(c)
            if entry:
                code = c
                break
    signals = [name for name, rx in RECENCY_SIGNALS.items() if rx.search(full)]
    if NEW_LABEL.search(full):
        signals.append("new A-G energy label")

    if ev:
        top = max(e.strength for e in ev)
        best = [e for e in ev if e.strength == top]
        newest = max(best, key=lambda e: e.year)
        if newest.year < min_year:
            return YearResult(TOO_OLD, newest.year, newest.reason, code, signals)
        if top == 3:
            return YearResult(CONFIRMED, newest.year, newest.reason, code, signals)
        return YearResult(LIKELY, newest.year, newest.reason, code, signals)

    if entry and entry.verified:
        if entry.year_min is not None and entry.year_min >= min_year:
            return YearResult(LIKELY, entry.year_min, f"model {code} from {entry.year_min}", code, signals)
        if entry.year_max is not None and entry.year_max < min_year:
            return YearResult(TOO_OLD, entry.year_max, f"model {code} until {entry.year_max}", code, signals)
    if entry and entry.verified and signals:
        # A sourced model whose range straddles min_year, plus recency signals.
        return YearResult(LIKELY, None, f"model {code} + {', '.join(signals[:3])}", code, signals)
    return YearResult(UNKNOWN, None, "", code, signals)
