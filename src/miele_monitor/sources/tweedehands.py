"""2ememain.be / 2dehands.be (same listings) via the site's own JSON search endpoint.

See docs/2ememain-endpoint.md for the verified parameters. The parse_* functions
are pure and tested against saved responses; TweedehandsSource does the I/O.
All response content is untrusted: every field is type-checked before use.
"""

from __future__ import annotations

import asyncio
import html as htmllib
import json
import logging
import random
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

import httpx

from miele_monitor.config import Config
from miele_monitor.models import (
    PRICE_BID_FROM,
    PRICE_FIXED,
    PRICE_FREE,
    PRICE_ON_REQUEST,
    PRICE_UNKNOWN,
    Listing,
)
from miele_monitor.sources.base import SeenFn, Source, SourceError

log = logging.getLogger(__name__)

SOURCE = "2ememain"
DEFAULT_DOMAIN = "www.2ememain.be"
SEARCH_PATH = "/lrp/api/search"
PAGE_SIZE = 30  # the endpoint caps limit at 30
MAX_PAGES = 2

L1_WHITE_GOODS = 537

# categoryId -> appliance type. Primary type signal.
CATEGORY_TYPES: dict[int, str] = {
    563: "washer",  # Lave-linge / Wasmachines
    562: "dryer",  # Sèche-linge / Droogkasten
    3170: "washer_dryer",  # Lave-linges séchants / Was-droogcombinaties
    544: "fridge",  # Réfrigérateurs & Frigos / Koelkasten
    540: "freezer",  # Congélateurs / Diepvriezers
}
L2_DISHWASHER = 560  # only when dishwashers are wanted, otherwise excluded below
# categoryId whose type must be decided from keywords (Jardin > Sèche-linge & Lave-linge).
CATEGORY_KEYWORD_TYPES: dict[int, tuple[str, ...]] = {2899: ("washer_dryer", "dryer", "washer")}
# Hard exclusions by category: dishwashers, vacuums, ovens, hobs, coffee machines and accessories, parts.
CATEGORY_EXCLUDED: frozenset[int] = frozenset({560, 556, 552, 546, 545, 3182, 1982})

ROUTE_TYPE = "type"
ROUTE_EXCLUDE = "exclude"
ROUTE_KEYWORDS = "keywords"


@dataclass(frozen=True)
class CategoryRoute:
    kind: str  # ROUTE_TYPE | ROUTE_EXCLUDE | ROUTE_KEYWORDS
    type: str | None = None  # set for ROUTE_TYPE
    allowed: tuple[str, ...] | None = None  # ROUTE_KEYWORDS: restrict keyword result, None = any


def route_category(category_id: int | None, dishwashers: bool = False) -> CategoryRoute:
    if dishwashers and category_id == L2_DISHWASHER:
        return CategoryRoute(ROUTE_TYPE, "dishwasher")
    if category_id in CATEGORY_TYPES:
        return CategoryRoute(ROUTE_TYPE, CATEGORY_TYPES[category_id])
    if category_id in CATEGORY_EXCLUDED:
        return CategoryRoute(ROUTE_EXCLUDE)
    if category_id in CATEGORY_KEYWORD_TYPES:
        return CategoryRoute(ROUTE_KEYWORDS, allowed=CATEGORY_KEYWORD_TYPES[category_id])
    return CategoryRoute(ROUTE_KEYWORDS)


def l2_ids_for_types(types: list[str]) -> list[int]:
    return [cid for cid, t in CATEGORY_TYPES.items() if t in types] + (
        [L2_DISHWASHER] if "dishwasher" in types else [])


# ---------------------------------------------------------------- dates

_MONTHS: dict[str, int] = {
    # FR
    "janv": 1, "janvier": 1, "févr": 2, "fevr": 2, "février": 2, "fév": 2, "mars": 3, "avr": 4, "avril": 4,
    "mai": 5, "juin": 6, "juil": 7, "juillet": 7, "août": 8, "aout": 8, "sept": 9, "oct": 10, "nov": 11,
    "déc": 12, "dec": 12,
    # NL
    "jan": 1, "feb": 2, "mrt": 3, "maart": 3, "apr": 4, "mei": 5, "jun": 6, "juni": 6, "jul": 7, "juli": 7,
    "aug": 8, "sep": 9, "okt": 10,
}
_RELATIVE: dict[str, int] = {
    "aujourd'hui": 0, "aujourd’hui": 0, "vandaag": 0, "today": 0,
    "hier": 1, "gisteren": 1, "yesterday": 1,
    "avant-hier": 2, "eergisteren": 2,
}
_ABS_DATE = re.compile(r"^\s*(\d{1,2})\s+([^\W\d_]+)\.?\s+(\d{2}|\d{4})\s*$", re.UNICODE)


def parse_listing_date(text: Any, today: date) -> date | None:
    """Relative ('Hier', 'Eergisteren') or 'DD mon. YY' in FR or NL. None when unparseable."""
    if not isinstance(text, str):
        return None
    t = text.strip().lower()
    if t in _RELATIVE:
        return today - timedelta(days=_RELATIVE[t])
    m = _ABS_DATE.match(t)
    if not m:
        return None
    month = _MONTHS.get(m.group(2))
    if month is None:
        return None
    year = int(m.group(3))
    if year < 100:
        year += 2000
    try:
        return date(year, month, int(m.group(1)))
    except ValueError:
        return None


# ---------------------------------------------------------------- listings


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _str(v: Any) -> str:
    return v if isinstance(v, str) else ""


def parse_price(price_info: Any) -> tuple[float | None, str]:
    if not isinstance(price_info, dict):
        return None, PRICE_UNKNOWN
    ptype = price_info.get("priceType")
    cents = _int(price_info.get("priceCents"))
    if ptype == "FREE":
        return 0.0, PRICE_FREE
    if ptype in ("FIXED", "MIN_BID"):
        if cents is None:
            return None, PRICE_UNKNOWN
        return cents / 100.0, PRICE_FIXED if ptype == "FIXED" else PRICE_BID_FROM
    if ptype in ("FAST_BID", "SEE_DESCRIPTION", "NOTK", "EXCHANGE", "RESERVED"):
        return None, PRICE_ON_REQUEST
    return None, PRICE_UNKNOWN


def _image_url(item: dict[str, Any]) -> str | None:
    urls = item.get("imageUrls")
    url = urls[0] if isinstance(urls, list) and urls and isinstance(urls[0], str) else None
    if url is None:
        pics = item.get("pictures")
        if isinstance(pics, list) and pics and isinstance(pics[0], dict):
            url = pics[0].get("largeUrl") or pics[0].get("url")
            url = url if isinstance(url, str) else None
    if not url:
        return None
    if url.startswith("//"):
        url = "https:" + url
    return url if url.startswith("https://") else None


def parse_listing(item: Any, domain: str, today: date) -> Listing | None:
    if not isinstance(item, dict):
        return None
    item_id = _str(item.get("itemId"))
    vip = _str(item.get("vipUrl"))
    if not re.fullmatch(r"[am]\d+", item_id) or not vip.startswith("/"):
        return None
    loc = item.get("location") if isinstance(item.get("location"), dict) else {}
    dist_m = _num(loc.get("distanceMeters"))
    price, ptype = parse_price(item.get("priceInfo"))
    description = _str(item.get("categorySpecificDescription")) or _str(item.get("description"))
    return Listing(
        source=SOURCE,
        listing_id=item_id,
        url=f"https://{domain}{vip}",
        title=_str(item.get("title")).strip(),
        description=description.strip(),
        price_eur=price,
        price_type=ptype,
        location=_str(loc.get("cityName")),
        distance_km=(dist_m / 1000.0) if dist_m is not None and dist_m >= 0 else None,
        image_url=_image_url(item),
        posted_at_approx=parse_listing_date(item.get("date"), today),
        lat=_num(loc.get("latitude")),
        lon=_num(loc.get("longitude")),
        category_id=_int(item.get("categoryId")),
        commercial=item_id.startswith("a"),
        promoted=item.get("priorityProduct") not in (None, "NONE"),
        raw=item,
    )


def parse_search(data: Any, domain: str, today: date, include_business_ads: bool = False) -> list[Listing]:
    if not isinstance(data, dict) or not isinstance(data.get("listings"), list):
        raise SourceError("search response has no listings array")
    items: list[Any] = list(data["listings"])
    if include_business_ads and isinstance(data.get("topBlock"), list):
        items += data["topBlock"]
    out: list[Listing] = []
    seen: set[str] = set()
    for it in items:
        lst = parse_listing(it, domain, today)
        if lst is None or lst.listing_id in seen:
            continue
        if lst.commercial and not include_business_ads:
            continue
        seen.add(lst.listing_id)
        out.append(lst)
    return out


def extract_next_data_search(page_html: str) -> dict[str, Any] | None:
    """Search results embedded in a server-rendered search page (fallback path)."""
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page_html, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(1))
        sr = d["props"]["pageProps"]["searchRequestAndResponse"]
    except (ValueError, KeyError, TypeError):
        return None
    return sr if isinstance(sr, dict) else None


# ---------------------------------------------------------------- detail page


@dataclass
class DetailInfo:
    description: str | None
    posted_at: datetime | None
    category_id: int | None
    description_source: str | None  # "config" | "html" | None


class _DescriptionExtractor(HTMLParser):
    """Text of the first element whose class starts with Description-module-description."""

    _CLASS = re.compile(r"^Description-module-description(?:$|[_-][A-Za-z0-9_-]*$)")
    _VOID = {"br", "img", "hr", "input", "meta", "link", "wbr", "source"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.done = False
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.done:
            return
        if self.depth:
            if tag == "br":
                self.parts.append("\n")
            elif tag in ("p", "div", "li"):
                self.parts.append("\n")
            if tag not in self._VOID:
                self.depth += 1
            return
        classes = (dict(attrs).get("class") or "").split()
        if any(self._CLASS.match(c) for c in classes) and tag not in self._VOID:
            self.depth = 1

    def handle_endtag(self, tag: str) -> None:
        if self.depth and not self.done and tag not in self._VOID:
            self.depth -= 1
            if self.depth == 0:
                self.done = True

    def handle_data(self, data: str) -> None:
        if self.depth and not self.done:
            self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts)
        lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in raw.split("\n")]
        return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _config_json(page_html: str) -> dict[str, Any] | None:
    m = re.search(r"window\.__CONFIG__\s*=\s*(\{.*?\});\s*</script>", page_html, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(1))
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def _parse_iso(v: Any) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def parse_detail(page_html: str) -> DetailInfo:
    cfg = _config_json(page_html) or {}
    listing = cfg.get("listing") if isinstance(cfg.get("listing"), dict) else {}
    stats = listing.get("stats") if isinstance(listing.get("stats"), dict) else {}
    category = listing.get("category") if isinstance(listing.get("category"), dict) else {}

    desc: str | None = None
    src: str | None = None
    cfg_desc = listing.get("description")
    if isinstance(cfg_desc, str) and cfg_desc.strip():
        # The JSON copy may contain markup: reduce it to text.
        text = re.sub(r"<br\s*/?>|</p>", "\n", cfg_desc, flags=re.I)
        desc = htmllib.unescape(re.sub(r"<[^>]+>", "", text)).strip()
        src = "config"
    else:
        ex = _DescriptionExtractor()
        try:
            ex.feed(page_html)
        except Exception:  # noqa: BLE001 - malformed markup: keep what we have
            pass
        t = ex.text()
        if t:
            desc, src = t, "html"
    return DetailInfo(desc, _parse_iso(stats.get("since")), _int(category.get("id")), src)


# ---------------------------------------------------------------- client

BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept-Language": "fr-BE,fr;q=0.9,nl-BE;q=0.8,nl;q=0.7,en;q=0.6",
}
RETRY_STATUSES = frozenset({403, 429, 500, 502, 503, 504})

SleepFn = Callable[[float], Awaitable[None]]


class TweedehandsSource(Source):
    name = "tweedehands"
    listing_source = SOURCE

    def __init__(
        self,
        cfg: Config,
        *,
        seen: SeenFn,
        client: httpx.AsyncClient | None = None,
        sleep: SleepFn = asyncio.sleep,
        rng: random.Random | None = None,
        max_retries: int = 2,
        backoff_base_s: float = 5.0,
    ) -> None:
        sc = cfg.sources.get("tweedehands")
        extra = sc.extra if sc else {}
        self.domain: str = str(extra.get("domain", DEFAULT_DOMAIN))
        if not re.fullmatch(r"www\.(2ememain|2dehands)\.be", self.domain):
            raise ValueError(f"unsupported domain {self.domain!r}")
        self.include_business_ads = bool(extra.get("include_business_ads", False))
        self.max_pages = max(1, min(int(extra.get("max_pages", MAX_PAGES)), 10))
        self.query_b = bool(extra.get("query_without_category", True))
        self.playwright_fallback = bool(extra.get("playwright_fallback", False))
        self.cfg = cfg
        self.seen = seen
        self.tz = ZoneInfo(cfg.timezone)
        self._client = client or httpx.AsyncClient(
            headers=BROWSER_HEADERS,
            timeout=httpx.Timeout(20.0),
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            follow_redirects=True,
        )
        self._own_client = client is None
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._max_retries = max_retries
        self._backoff = backoff_base_s
        self._requests_this_run = 0
        # Runtime radius (Telegram /radius) used for the server-side distanceMeters; None = config.
        self.radius_km: Callable[[], float | None] = lambda: None
        self.last_primary_count = 0
        self.last_warning: str | None = None

    async def aclose(self) -> None:
        if self._own_client:
            await self._client.aclose()

    # -- requests

    async def _polite_delay(self) -> None:
        if self._requests_this_run:
            await self._sleep(self._rng.uniform(1.0, 3.0))
        self._requests_this_run += 1

    async def _get(self, path: str, params: list[tuple[str, str]] | None, accept: str) -> httpx.Response:
        url = f"https://{self.domain}{path}"
        last = ""
        for attempt in range(self._max_retries + 1):
            await self._polite_delay()
            try:
                r = await self._client.get(url, params=params, headers={"Accept": accept})
            except httpx.HTTPError as e:
                last = f"{type(e).__name__}: {e}"
            else:
                if r.status_code == 200:
                    return r
                last = f"HTTP {r.status_code} from {path}"
                if r.status_code not in RETRY_STATUSES:
                    break
                if attempt < self._max_retries:
                    wait = self._backoff * (3 ** attempt)
                    ra = r.headers.get("Retry-After", "")
                    if ra.isdigit():
                        wait = max(wait, min(float(ra), 300.0))
                    log.warning("%s: %s, retry %d in %.0fs", self.name, last, attempt + 1, wait)
                    await self._sleep(wait)
                    continue
                break
            if attempt < self._max_retries:
                await self._sleep(self._backoff * (3 ** attempt))
        raise SourceError(last or "request failed")

    def search_params(self, *, with_category: bool, offset: int, brand: str = "miele") -> list[tuple[str, str]]:
        p: list[tuple[str, str]] = [
            ("query", brand),
            ("limit", str(PAGE_SIZE)),
            ("offset", str(offset)),
            ("sortBy", "SORT_INDEX"),
            ("sortOrder", "DECREASING"),
        ]
        if with_category:
            p.append(("l1CategoryId", str(L1_WHITE_GOODS)))
            # Repeated l2CategoryIds filters server-side (verified); a comma list is a 400.
            p += [("l2CategoryIds", str(c)) for c in l2_ids_for_types(self.cfg.enabled_types())]
        loc = self.cfg.location
        p += [("postcode", loc.postcode), ("distanceMeters", str(int(self.effective_radius_km() * 1000)))]
        return p

    def effective_radius_km(self) -> float:
        r = self.radius_km()
        return float(r) if r else self.cfg.location.max_distance_km

    async def search(self, *, with_category: bool, offset: int, brand: str = "miele") -> list[Listing]:
        r = await self._get(SEARCH_PATH, self.search_params(with_category=with_category, offset=offset, brand=brand),
                            "application/json")
        try:
            data = r.json()
        except ValueError as e:
            raise SourceError("search response is not JSON") from e
        return parse_search(data, self.domain, datetime.now(self.tz).date(), self.include_business_ads)

    async def _run_query(self, with_category: bool) -> list[Listing]:
        """Newest first, brand by brand; goes one page deeper while everything on the page is new."""
        out: list[Listing] = []
        for brand in self.cfg.brands:
            for n in range(self.max_pages):
                page = await self.search(with_category=with_category, offset=n * PAGE_SIZE, brand=brand)
                out += page
                organic = [x for x in page if not x.promoted] if n or self.max_pages > MAX_PAGES else page
                if len(page) < PAGE_SIZE - 5 or any(self.seen(SOURCE, x.listing_id) for x in organic):
                    break
        return out

    async def fetch(self) -> list[Listing]:
        self._requests_this_run = 0
        self.last_warning = None
        try:
            a = await self._run_query(True)  # failure here fails the run
        except SourceError as e:
            if not self.playwright_fallback:
                raise
            log.warning("%s: JSON endpoint failed (%s), trying the browser fallback", self.name, e)
            a = await self._browser_query(True)
        self.last_primary_count = len(a)
        b: list[Listing] = []
        if self.query_b:
            try:
                b = await self._run_query(False)
            except SourceError as e:
                self.last_warning = f"query without category failed: {e}"
                log.warning("%s: %s", self.name, self.last_warning)
        merged: dict[str, Listing] = {}
        for x in a + b:
            merged.setdefault(x.listing_id, x)
        return list(merged.values())

    async def _browser_query(self, with_category: bool) -> list[Listing]:
        from miele_monitor.sources.tweedehands_browser import browser_search

        loc = self.cfg.location
        out: list[Listing] = []
        for brand in self.cfg.brands:
            data = await browser_search(self.domain, with_category, loc.postcode,
                                        int(self.effective_radius_km() * 1000), brand)
            # The page covers all of L1 537; excluded categories are dropped by classification.
            out += parse_search(data, self.domain, datetime.now(self.tz).date(), self.include_business_ads)
        return out

    async def fetch_image(self, url: str) -> bytes | None:
        host = httpx.URL(url).host
        if not url.startswith("https://") or not re.fullmatch(r"([a-z0-9-]+\.)*(2dehands|2ememain|marktplaats)\.(com|be|nl)", host):
            return None
        await self._polite_delay()
        r = await self._client.get(url, headers={"Accept": "image/jpeg,image/png,image/webp"})
        return r.content if r.status_code == 200 and len(r.content) <= 8_000_000 else None

    async def enrich(self, listing: Listing) -> bool:
        """Fetch the detail page; never raises (a detail failure must not block an alert)."""
        path = listing.url.removeprefix(f"https://{self.domain}")
        if not path.startswith("/v/"):
            return False
        try:
            r = await self._get(path, None, "text/html,application/xhtml+xml")
            info = parse_detail(r.text)
        except Exception as e:  # noqa: BLE001
            log.info("%s: detail fetch failed for %s: %s", self.name, listing.listing_id, e)
            return False
        if info.description and len(info.description) > len(listing.description):
            listing.description = info.description
        if info.posted_at:
            listing.posted_at = info.posted_at
        listing.detail_fetched = True
        log.debug("%s: detail %s description via %s", self.name, listing.listing_id, info.description_source)
        return True
