"""Turns raw listings into alert candidates: classification, filters, year evidence."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime

from miele_monitor.classify import Classification, classify
from miele_monitor.config import Config
from miele_monitor.deals import Deal, Dealer
from miele_monitor.models import PRICE_FREE, PRICE_ON_REQUEST, PRICE_UNKNOWN, Listing
from miele_monitor.sources import tweedehands
from miele_monitor.specs import SpecCheck, check_specs
from miele_monitor.year import TOO_OLD, UNKNOWN, ModelKnowledge, ModelTable, YearResult, detect_year

log = logging.getLogger(__name__)


@dataclass
class Overrides:
    """Runtime settings from Telegram commands; None means use config.yaml."""

    max_price_eur: dict[str, float] | None = None
    max_distance_km: float | None = None
    send_unknown_year: bool | None = None


@dataclass
class Candidate:
    listing: Listing
    classification: Classification
    year: YearResult | None = None
    dropped: str | None = None
    specs: SpecCheck | None = None
    deal: Deal | None = None

    @property
    def passes(self) -> bool:
        return self.dropped is None


def _route(listing: Listing, dishwashers: bool = False) -> tuple[str, str | None, tuple[str, ...] | None]:
    if listing.source == tweedehands.SOURCE:
        r = tweedehands.route_category(listing.category_id, dishwashers)
        return r.kind, r.type, r.allowed
    return tweedehands.ROUTE_KEYWORDS, None, None


def price_filter(listing: Listing, typ: str, cfg: Config, ov: Overrides) -> str | None:
    if listing.price_type in (PRICE_ON_REQUEST, PRICE_UNKNOWN) or listing.price_eur is None:
        return None  # no price to judge: skip min/max filters
    if listing.price_type == PRICE_FREE:
        return None
    max_prices = {**cfg.filters.max_price_eur, **(ov.max_price_eur or {})}
    if listing.price_eur < cfg.filters.min_price_eur:
        return f"price {listing.price_eur:.0f} < min {cfg.filters.min_price_eur:.0f}"
    cap = max_prices.get(typ)
    if cap is not None and listing.price_eur > cap:
        return f"price {listing.price_eur:.0f} > max {cap:.0f} for {typ}"
    return None


def evaluate(listing: Listing, cfg: Config, models: ModelTable | ModelKnowledge, today: date,
             ov: Overrides | None = None) -> Candidate:
    ov = ov or Overrides()
    kind, rtype, allowed = _route(listing, bool(cfg.categories.get("dishwasher")))
    c = classify(listing, route_kind=kind, route_type=rtype, route_allowed=allowed,
                 exclude_words=cfg.filters.exclude_words, brands=cfg.brands,
                 dishwashers=bool(cfg.categories.get("dishwasher")))
    cand = Candidate(listing, c)
    log.debug("classify %s:%s path=%s type=%s terms=%s excluded=%s", listing.source, listing.listing_id,
              c.path, c.type, c.matched_terms, c.excluded_reason)
    if not c.accepted:
        cand.dropped = c.excluded_reason or c.path
        return cand
    assert c.type is not None
    if not cfg.categories.get(c.type):
        cand.dropped = f"type {c.type} disabled"
        return cand
    reason = price_filter(listing, c.type, cfg, ov)
    if reason:
        cand.dropped = reason
        return cand
    max_km = ov.max_distance_km if ov.max_distance_km is not None else cfg.location.max_distance_km
    if listing.distance_km is not None and listing.distance_km > max_km:
        cand.dropped = f"distance {listing.distance_km:.0f} km > {max_km:.0f}"
        return cand
    return apply_year(cand, cfg, models, today, ov)


def apply_year(cand: Candidate, cfg: Config, models: ModelTable | ModelKnowledge, today: date,
               ov: Overrides | None = None) -> Candidate:
    ov = ov or Overrides()
    x = cand.listing
    posted = x.posted_at.date() if x.posted_at else x.posted_at_approx
    description = f"{x.description}\n{x.photo_text}" if x.photo_text else x.description
    cand.year = detect_year(x.title, description, min_year=cfg.filters.min_year, today=today,
                            posted=posted, models=models, appliance_type=cand.classification.type,
                            legacy_too_old=cfg.year.legacy_codes_too_old, listing_key=x.key)
    send_unknown = ov.send_unknown_year if ov.send_unknown_year is not None else cfg.filters.send_unknown_year
    cand.dropped = None
    if cand.year.status == TOO_OLD:
        cand.dropped = f"too old: {cand.year.reason}"
    elif cand.year.status == UNKNOWN and not send_unknown:
        cand.dropped = "year unknown"
    if not cand.year.range_known and x.photo_range:
        cand.year.range_min, cand.year.range_max = x.photo_range
        cand.year.range_from_photo = True
    cand.specs = check_specs(x, cand.classification.type or "", cand.year.model_code, cfg.requirements)
    if cand.dropped is None:
        cand.dropped = cand.specs.dropped
    return cand


def rate(cand: Candidate, dealer: Dealer, now: datetime, only_deals: bool = False) -> Candidate:
    """Rates an accepted listing. With only_deals, one that is not a good deal is dropped with a reason that
    starts with 'price', so that a later price cut can still alert."""
    c, x = cand.classification, cand.listing
    if c.type is None or c.brand is None or cand.year is None:
        return cand
    cand.deal = dealer.rate(key=x.key, brand=c.brand, typ=c.type, code=cand.year.model_code, price=x.price_eur, now=now)
    if only_deals and cand.dropped is None and not cand.deal.is_good:
        cand.dropped = f"price not a deal ({cand.deal.rating})"
    return cand


def needs_detail(cand: Candidate) -> bool:
    return (cand.classification.accepted and cand.year is not None and cand.year.status == UNKNOWN
            and not cand.listing.detail_fetched)


def detail_priority(cands: list[Candidate], cap: int) -> list[Candidate]:
    """Unknown-year candidates to open, best first: with a model code, then priced within
    limits (lowest first), then the rest. Callers skip this entirely while seeding."""
    pool = [c for c in cands if needs_detail(c)]

    def key(c: Candidate) -> tuple[int, int, float]:
        has_code = 0 if c.year and c.year.model_code else 1
        price = c.listing.price_eur
        priced = 0 if price is not None else 1
        return (has_code, priced, price if price is not None else 0.0)

    return sorted(pool, key=key)[:cap]


def is_legacy_drop(cand: Candidate) -> bool:
    return cand.year is not None and cand.year.legacy and cand.dropped is not None
