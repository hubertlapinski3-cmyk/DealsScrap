"""Source interface and per-source health bookkeeping."""

from __future__ import annotations

import abc
import time
from dataclasses import dataclass, field
from typing import Callable

from miele_monitor.models import Listing

# Called with (source, listing_id); True when the listing is already in the DB.
SeenFn = Callable[[str, str], bool]


class SourceError(RuntimeError):
    """A run of a source failed (network, block, bad response)."""


@dataclass
class HealthEvent:
    kind: str  # "paused" | "probable_breakage" | "recovered"
    source: str
    message: str


@dataclass
class SourceHealth:
    source: str
    max_failures: int = 3
    pause_s: float = 30 * 60
    max_zero_runs: int = 3
    consecutive_failures: int = 0
    zero_runs: int = 0
    paused_until: float = 0.0
    breakage_reported: bool = False
    pause_reported: bool = False
    last_error: str | None = None
    clock: Callable[[], float] = field(default=time.time, repr=False)

    def is_paused(self) -> bool:
        return self.clock() < self.paused_until

    def clear_pause(self) -> None:
        self.paused_until = 0.0
        self.consecutive_failures = 0

    def record_failure(self, error: str) -> HealthEvent | None:
        self.consecutive_failures += 1
        self.last_error = error
        if self.consecutive_failures >= self.max_failures:
            self.consecutive_failures = 0
            self.paused_until = self.clock() + self.pause_s
            self.pause_reported = True
            return HealthEvent("paused", self.source,
                               f"{self.max_failures} consecutive failures, paused for {int(self.pause_s // 60)} min. Last error: {error}")
        return None

    def record_success(self, primary_count: int) -> HealthEvent | None:
        """primary_count: results of the main query (Query A)."""
        self.consecutive_failures = 0
        self.last_error = None
        if self.pause_reported:
            self.pause_reported = False
            if primary_count > 0:
                self.zero_runs = 0
                self.breakage_reported = False
            return HealthEvent("recovered", self.source, "working again after the error pause")
        if primary_count > 0:
            recovered = self.breakage_reported
            self.zero_runs = 0
            self.breakage_reported = False
            if recovered:
                return HealthEvent("recovered", self.source, "results are back")
            return None
        self.zero_runs += 1
        if self.zero_runs >= self.max_zero_runs and not self.breakage_reported:
            self.breakage_reported = True
            return HealthEvent("probable_breakage", self.source,
                               f"main query returned zero results for {self.zero_runs} consecutive runs")
        return None


class Source(abc.ABC):
    name: str  # config key, runs table, seeding
    listing_source: str = ""  # Listing.source of what it returns; defaults to name

    @property
    def listing_source_name(self) -> str:
        return self.listing_source or self.name

    @abc.abstractmethod
    async def fetch(self) -> list[Listing]:
        """One polling run. Raises SourceError on failure."""

    async def enrich(self, listing: Listing) -> bool:
        """Optionally fill in the full description and exact time. Never raises."""
        return False

    async def fetch_image(self, url: str) -> bytes | None:
        """The listing photo, or None when this source does not download photos."""
        return None

    async def aclose(self) -> None:
        return None
