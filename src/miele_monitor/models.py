"""Plain data types shared by sources, classification and storage."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

APPLIANCE_TYPES: tuple[str, ...] = ("washer", "dryer", "washer_dryer", "fridge", "freezer", "wine_cooler")

# Normalised price types across sources.
PRICE_FIXED = "fixed"
PRICE_BIDDING = "bidding"
PRICE_FREE = "free"
PRICE_ON_REQUEST = "on_request"
PRICE_UNKNOWN = "unknown"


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
    posted_at: datetime | None = None
    lat: float | None = None
    lon: float | None = None
    category_id: int | None = None
    commercial: bool = False
    promoted: bool = False
    raw: dict[str, Any] = field(default_factory=dict, repr=False)

    @property
    def key(self) -> tuple[str, str]:
        return (self.source, self.listing_id)

    @property
    def text(self) -> str:
        return f"{self.title}\n{self.description}"
