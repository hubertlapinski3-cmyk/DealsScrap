"""--dry-run: run sources once, print would-be alerts, send nothing, write nothing."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from miele_monitor.config import Config
from miele_monitor.notify import alert_lines, format_alert_text
from miele_monitor.pipeline import Candidate, apply_year, evaluate, needs_detail
from miele_monitor.sources.tweedehands import TweedehandsSource
from miele_monitor.year import ModelTable, extract_model_codes

log = logging.getLogger(__name__)

FIXTURE_A = "search_l2_white_goods_postcode_1000_60km.json"
FIXTURE_B = "search_nocat_postcode_1000_60km.json"
FIXTURE_VIP = "vip_seche_linge.html"


def fixture_transport(fixtures: Path) -> httpx.MockTransport:
    """Serves saved responses instead of the network (offline dry-run)."""
    vip_html = (fixtures / FIXTURE_VIP).read_text(encoding="utf-8")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/lrp/api/search":
            if req.url.params.get("offset", "0") != "0":
                return httpx.Response(200, json={"listings": []})
            name = FIXTURE_A if "l1CategoryId" in req.url.params else FIXTURE_B
            return httpx.Response(200, content=(fixtures / name).read_bytes(),
                                  headers={"content-type": "application/json"})
        if "m2475094734" in req.url.path:
            return httpx.Response(200, text=vip_html)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def render(c: Candidate, cfg: Config) -> str:
    x = c.listing
    assert c.year is not None and c.classification.type
    lines = alert_lines(kind="NEW", source=x.source, type_=c.classification.type,
                        model_code=c.year.model_code or next(iter(extract_model_codes(x.text)), None),
                        price=x.price_eur, price_type=x.price_type, old_price=None, deal_pct=None,
                        year_label=c.year.label(cfg.filters.min_year), location=x.location,
                        distance_km=x.distance_km, title=x.title)
    return format_alert_text(lines, x.title, x.url)


async def dry_run(cfg: Config, models: ModelTable, fixtures: Path | None = None, show_dropped: bool = False) -> int:
    tz = ZoneInfo(cfg.timezone)
    client = None
    if fixtures is not None:
        client = httpx.AsyncClient(transport=fixture_transport(fixtures))

    async def no_sleep(_: float) -> None:
        return None

    src = TweedehandsSource(cfg, seen=lambda s, i: False, client=client,
                            **({"sleep": no_sleep} if fixtures is not None else {}))
    try:
        listings = await src.fetch()
        today = datetime.now(tz).date()
        cands = [evaluate(x, cfg, models, today) for x in listings]
        cap = int(cfg.sources["tweedehands"].get("detail_fetch_cap", 10))
        for c in [c for c in cands if needs_detail(c)][:cap]:
            if await src.enrich(c.listing):
                apply_year(c, cfg, models, today)
    finally:
        await src.aclose()
        if client is not None:
            await client.aclose()

    passing = [c for c in cands if c.passes]
    print(f"# dry-run {'(fixtures)' if fixtures else '(live)'}: fetched {len(listings)}, "
          f"would alert {len(passing)}, dropped {len(cands) - len(passing)}\n")
    for c in passing:
        print(render(c, cfg))
        print(f"  [path={c.classification.path} terms={','.join(c.classification.matched_terms)}"
              f"{' detail' if c.listing.detail_fetched else ''}]\n")
    if show_dropped:
        print("# dropped")
        for c in cands:
            if not c.passes:
                print(f"- {c.listing.listing_id} {c.listing.title[:60]!r}: {c.dropped}")
    return 0


