"""Deal rating: asking price against the price new in Belgian shops and against comparable listings.

A good deal meets both conditions: at most deals.max_pct_of_new of the new price, and cheaper than the
median of comparable listings (same brand and type, not excluded, seen recently).

New price: the lowest shop price for the exact model when prices.csv has it. Most second-hand models are no
longer sold, so otherwise the median of the lowest shop prices of the same brand and type is used and the
result is marked as an equivalent.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from statistics import median

from miele_monitor.config import DealConfig
from miele_monitor.specs import is_built_in
from miele_monitor.store import Store

GOOD, GOOD_UNCONFIRMED, FAIR, HIGH, NO_PRICE = "good", "good_unconfirmed", "fair", "high", "no_price"
RATING_FR = {GOOD: "Bon deal", GOOD_UNCONFIRMED: "Bon deal à confirmer", FAIR: "Prix correct", HIGH: "Trop cher",
             NO_PRICE: "Prix inconnu"}
RATING_ORDER = {GOOD: 0, GOOD_UNCONFIRMED: 1, FAIR: 2, HIGH: 3, NO_PRICE: 4}
SUSPICIOUS_PCT = 10.0


class PriceError(ValueError):
    pass


def _code(model: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", model.upper())


@dataclass(frozen=True)
class NewPrice:
    eur: float
    exact: bool
    shop: str = ""


class PriceTable:
    def __init__(self, rows: list[tuple[str, str, str, float, str]]) -> None:
        self.lowest: dict[tuple[str, str], tuple[float, str, str]] = {}  # (brand, code) -> price, shop, type
        for brand, typ, model, price, shop in rows:
            key = (brand, _code(model))
            if key not in self.lowest or price < self.lowest[key][0]:
                self.lowest[key] = (price, shop, typ)

    def lookup(self, brand: str, typ: str, code: str | None, built_in_only: bool = False) -> NewPrice | None:
        if code:
            # Bosch listings often drop the country suffix (WGG244ZM for WGG244ZMFG); Miele ones the options.
            hits = [(p, s) for (b, c), (p, s, t) in self.lowest.items()
                    if b == brand and t == typ and (c == code or (len(code) >= 5 and code[-1:].isalnum()
                                                                  and len(code) >= len(c) - 3 and c.startswith(code)))]
            if hits:
                p, s = min(hits)
                return NewPrice(p, True, s)
        pool = []
        for (b, c), (p, _s, t) in self.lowest.items():
            if b == brand and t == typ:
                if typ == "dishwasher" and built_in_only and _built_in_code(b, c) is False:
                    continue
                pool.append(p)
        return NewPrice(float(median(pool)), False) if pool else None


def _built_in_code(brand: str, code: str) -> bool | None:
    if brand == "bosch":
        return is_built_in("", code)
    m = re.match(r"G\d{4}(SCVI|SCI|SCU|SC|I)", code)
    return None if m is None else m.group(1) != "SC"


def load_prices(path: str | Path = "prices.csv") -> PriceTable:
    p = Path(path)
    if not p.exists():
        return PriceTable([])
    rows = []
    with p.open(encoding="utf-8", newline="") as fh:
        for i, r in enumerate(csv.DictReader(fh), start=2):
            try:
                price = float(r["price_eur"])
                if price <= 0:
                    raise ValueError("price must be positive")
                rows.append((r["brand"], r["type"], r["model"], price, r["shop"]))
            except (KeyError, TypeError, ValueError) as e:
                raise PriceError(f"{p} line {i}: {e}") from e
    return PriceTable(rows)


@dataclass
class Deal:
    rating: str
    pct_of_new: float | None = None
    new: NewPrice | None = None
    comparable_median: float | None = None
    comparable_count: int = 0
    suspicious: bool = False
    good_up_to: float | None = None  # highest price that would still be a good deal

    @property
    def is_good(self) -> bool:
        return self.rating in (GOOD, GOOD_UNCONFIRMED)

    @property
    def sort_key(self) -> tuple[int, float]:
        return RATING_ORDER[self.rating], self.pct_of_new if self.pct_of_new is not None else 999.0

    def label_fr(self) -> str:
        return RATING_FR[self.rating]

    def details_fr(self) -> list[str]:
        out = []
        if self.good_up_to is not None and self.comparable_median is not None:  # half of new alone is too generous
            out.append(f"bon prix jusqu'à {self.good_up_to:.0f} €")
        if self.new and self.pct_of_new is not None:
            kind = f"prix neuf {self.new.eur:.0f} €" if self.new.exact else f"modèle neuf équivalent {self.new.eur:.0f} €"
            out.append(f"{self.pct_of_new:.0f} % du neuf ({kind})")
        if self.comparable_median is not None:
            out.append(f"annonces similaires : {self.comparable_median:.0f} € en médiane ({self.comparable_count})")
        elif self.rating != NO_PRICE:
            out.append(f"pas assez d'annonces similaires ({self.comparable_count})")
        if self.suspicious:
            out.append("prix très bas : vérifier que la machine fonctionne")
        return out


class Dealer:
    def __init__(self, prices: PriceTable, store: Store, cfg: DealConfig, built_in_only: bool = False) -> None:
        self.prices, self.store, self.cfg, self.built_in_only = prices, store, cfg, built_in_only

    def rate(self, *, key: tuple[str, str], brand: str, typ: str, code: str | None, price: float | None,
             now: datetime) -> Deal:
        new = self.prices.lookup(brand, typ, code, self.built_in_only)
        comps = self.store.comparable_prices(brand, typ, now - timedelta(days=self.cfg.comparable_days), key)
        med = float(median(comps)) if len(comps) >= self.cfg.min_comparables else None
        limits = [new.eur * self.cfg.max_pct_of_new / 100] if new else []
        if med is not None:
            limits.append(med)
        good_up_to = 5 * (min(limits) // 5) if limits else None  # rounded down to 5 euro
        if price is None or price <= 1:  # 0 and 1 euro are placeholders on both sites
            return Deal(NO_PRICE, None, new, med, len(comps), good_up_to=good_up_to)
        pct = 100.0 * price / new.eur if new else None
        cheap_vs_new = pct is not None and pct <= self.cfg.max_pct_of_new
        if med is None:
            rating = GOOD_UNCONFIRMED if cheap_vs_new else HIGH
        elif cheap_vs_new and price < med:
            rating = GOOD
        else:
            rating = FAIR if cheap_vs_new or price < med else HIGH
        return Deal(rating, pct, new, med, len(comps), pct is not None and pct < SUSPICIOUS_PCT, good_up_to)
