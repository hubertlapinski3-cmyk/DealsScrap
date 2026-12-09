"""Plain data types shared by sources, classification and storage."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

APPLIANCE_TYPES: tuple[str, ...] = ("washer", "dryer", "washer_dryer", "fridge", "freezer", "wine_cooler")

# Normalised price types across sources.
PRICE_FIXED = "fixed"
PRICE_BID_FROM = "bid_from"  # a minimum bid: price_eur is set
PRICE_FREE = "free"  # price_eur 0, always passes the max price filter
PRICE_ON_REQUEST = "on_request"  # price_eur None, skips min/max price filters
PRICE_UNKNOWN = "unknown"

PRICE_LABELS = {
    PRICE_FIXED: "",
    PRICE_BID_FROM: "bid from",
    PRICE_FREE: "free",
    PRICE_ON_REQUEST: "price on request",
    PRICE_UNKNOWN: "price unknown",
}


@dataclass
class Listing:
    source: str
    listing_id: str
    url: str
    title: str
    description: str = ""
    price_eur: float | None = None
    price_type: str = PRICE_UNKNOWN
    location: str = ""
    postcode: str | None = None
    distance_km: float | None = None
    image_url: str | None = None
    posted_at: datetime | None = None  # exact, from a detail page
    posted_at_approx: date | None = None  # from relative search dates, display only
    lat: float | None = None
    lon: float | None = None
    category_id: int | None = None
    commercial: bool = False
    promoted: bool = False
    detail_fetched: bool = False
    raw: dict[str, Any] = field(default_factory=dict, repr=False)  # in memory only, never persisted

    @property
    def key(self) -> tuple[str, str]:
        return (self.source, self.listing_id)

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.description}"
