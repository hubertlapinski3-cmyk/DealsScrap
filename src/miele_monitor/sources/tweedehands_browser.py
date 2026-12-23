"""Fallback for when the JSON endpoint stops answering: render the search page
in Chromium and read the same search JSON the page itself loads.

Disabled by default (sources.tweedehands.playwright_fallback). Playwright is an
optional dependency, imported only when this path runs. It does not touch
CAPTCHAs or challenges: if the page does not yield results, it fails.

Order of extraction:
1. the /lrp/api/search XHR the page makes (identical to the endpoint JSON),
2. the server-rendered __NEXT_DATA__ search response.
Both feed tweedehands.parse_search, so there is one parser.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from urllib.parse import quote

from miele_monitor.sources.base import SourceError
from miele_monitor.sources.tweedehands import SEARCH_PATH, extract_next_data_search

log = logging.getLogger(__name__)


def search_page_url(domain: str, with_category: bool, postcode: str, distance_m: int, brand: str = "miele") -> str:
    # The search page keeps filters in the URL fragment; the l1 path segment restricts to 537.
    # The fragment format is not verified from this environment; the SSR fallback still works without it.
    path = f"/l/electromenager/q/{quote(brand)}/" if with_category else f"/q/{quote(brand)}/"
    frag = f"#postcode:{quote(postcode)}|distanceMeters:{distance_m}|sortBy:SORT_INDEX|sortOrder:DECREASING"
    return f"https://{domain}{path}{frag}"


async def browser_search(domain: str, with_category: bool, postcode: str, distance_m: int,
                         brand: str = "miele", timeout_ms: int = 30000) -> dict[str, Any]:
    try:
        from playwright.async_api import async_playwright
    except ImportError as e:
        raise SourceError("playwright is not installed (pip install '.[facebook]')") from e

    captured: list[dict[str, Any]] = []
    url = search_page_url(domain, with_category, postcode, distance_m, brand)
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page(locale="fr-BE")

            async def on_response(resp: Any) -> None:
                if SEARCH_PATH in resp.url and resp.status == 200:
                    try:
                        captured.append(json.loads(await resp.text()))
                    except Exception:  # noqa: BLE001
                        pass

            page.on("response", on_response)
            await page.goto(url, wait_until="networkidle", timeout=timeout_ms)
            html = await page.content()
        finally:
            await browser.close()
    for data in reversed(captured):
        if isinstance(data, dict) and isinstance(data.get("listings"), list):
            return data
    sr = extract_next_data_search(html)
    if sr is None:
        raise SourceError("browser fallback: no search data on page")
    return sr
