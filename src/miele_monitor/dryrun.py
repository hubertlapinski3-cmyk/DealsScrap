"""--dry-run: run sources once, print would-be alerts, send nothing, write nothing."""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from miele_monitor.alerts import KIND_NEW, Alert
from miele_monitor.config import Config
from miele_monitor.deals import Dealer, load_prices
from miele_monitor.pipeline import Candidate, apply_year, detail_priority, evaluate, is_legacy_drop, rate
from miele_monitor.sources.tweedehands import TweedehandsSource
from miele_monitor.store import Store
from miele_monitor.year import UNKNOWN, MemoryEvidence, ModelKnowledge, ModelTable, Observation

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


def record_evidence(cands: list[Candidate], evidence: MemoryEvidence) -> int:
    added = 0
    for c in cands:
        y = c.year
        if y and y.model_code and y.observation and not y.legacy:
            year, kind = y.observation
            added += evidence.add(Observation(y.model_code, year, kind, c.listing.source, c.listing.listing_id))
    return added


def unverified_codes(cands: list[Candidate]) -> Counter[str]:
    return Counter(c.year.model_code for c in cands
                   if c.year and c.year.model_code and not c.year.model_verified and not c.year.legacy)


async def dry_run(cfg: Config, models: ModelTable, fixtures: Path | None = None, show_dropped: bool = False) -> int:
    tz = ZoneInfo(cfg.timezone)
    client = httpx.AsyncClient(transport=fixture_transport(fixtures)) if fixtures is not None else None

    async def no_sleep(_: float) -> None:
        return None

    evidence = MemoryEvidence()
    know = ModelKnowledge(models, {}, evidence)
    src = TweedehandsSource(cfg, seen=lambda s, i: False, client=client,
                            **({"sleep": no_sleep} if fixtures is not None else {}))
    try:
        listings = await src.fetch()
        today = datetime.now(tz).date()
        cands = [evaluate(x, cfg, know, today) for x in listings]
        cap = int(cfg.sources["tweedehands"].get("detail_fetch_cap", 10))
        for c in detail_priority(cands, cap):
            if await src.enrich(c.listing):
                apply_year(c, cfg, know, today)
        evidence_rows = record_evidence(cands, evidence)
        for c in cands:  # a second look with this run's evidence
            if c.year and c.year.status == UNKNOWN:
                apply_year(c, cfg, know, today)
        dealer = Dealer(load_prices(), Store(":memory:"), cfg.deals, cfg.requirements.dishwasher_built_in_only)
        for c in cands:
            rate(c, dealer, datetime.now(tz), cfg.alerts.only_deals)
    finally:
        await src.aclose()
        if client is not None:
            await client.aclose()

    passing = [c for c in cands if c.passes]
    alerts = sorted((Alert(KIND_NEW, c, min_year=cfg.filters.min_year) for c in passing), key=lambda a: a.sort_key)
    if cfg.alerts.unknown_year_mode == "off":
        alerts = [a for a in alerts if not a.unknown_year]
    statuses = Counter(c.year.status for c in cands if c.year)
    legacy = sum(is_legacy_drop(c) for c in cands)
    print(f"# dry-run {'(fixtures)' if fixtures else '(live)'}: fetched {len(listings)}, "
          f"would alert {len(alerts)}, dropped {len(cands) - len(passing)}")
    print(f"# year status (classified listings): {dict(sorted(statuses.items()))}")
    print(f"# legacy drops: {legacy}; evidence rows: {evidence_rows}; "
          f"details fetched: {sum(c.listing.detail_fetched for c in cands)}")
    top = unverified_codes(cands).most_common(10)
    print(f"# unverified model codes: {', '.join(f'{k} x{v}' for k, v in top) or 'none'}\n")
    for a in alerts:
        print(a.text())
        c = a.candidate
        print(f"  [path={c.classification.path} terms={','.join(c.classification.matched_terms)}"
              f"{' detail' if c.listing.detail_fetched else ''}]\n")
    if show_dropped:
        print("# dropped")
        for c in cands:
            if not c.passes:
                print(f"- {c.listing.listing_id} {c.listing.title[:60]!r}: {c.dropped}")
    return 0
