"""EPREL (EU energy label database) as a model-year source: STUB, disabled.

EPREL lists an "on-market start date" for every model registered under the current
energy labels (washing machines and washer-dryers since 2021, refrigerating appliances
since 2021, tumble dryers under the newer label). Its Public API needs an API key; the
key is requested from the European Commission with a digitally signed request (a Belgian
eID can sign it). Put the key in .env as EPREL_API_KEY and set year_sources.eprel.enabled.

No network call is implemented yet: the request format has not been verified from the
build environment, which EPREL refuses without a key.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass
class EprelResult:
    model_identifier: str
    on_market_start_year: int | None
    registration_number: str | None
    url: str | None


class EprelNotConfigured(RuntimeError):
    pass


class EprelSource:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.api_key_present = bool(os.environ.get("EPREL_API_KEY"))

    def available(self) -> bool:
        return self.enabled and self.api_key_present

    async def lookup(self, model_identifier: str) -> EprelResult | None:
        if not self.available():
            raise EprelNotConfigured("EPREL lookup is disabled or EPREL_API_KEY is missing")
        raise NotImplementedError("EPREL API calls are not implemented yet")
