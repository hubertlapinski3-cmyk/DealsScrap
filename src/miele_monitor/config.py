"""Load and validate config.yaml and secrets from .env.

Secrets live only in the environment (.env). The token is registered for
redaction the moment it is read, and is never part of repr().
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

from miele_monitor.models import APPLIANCE_TYPES
from miele_monitor.secrets import register_secret


class ConfigError(ValueError):
    pass


@dataclass
class Location:
    postcode: str
    lat: float
    lon: float
    max_distance_km: float


@dataclass
class Filters:
    max_price_eur: dict[str, float]
    min_price_eur: float
    min_year: int
    send_unknown_year: bool
    exclude_words: list[str]


@dataclass
class SourceConfig:
    enabled: bool
    interval_min: float
    jitter_sec: float
    extra: dict[str, Any] = field(default_factory=dict)

    def get(self, key: str, default: Any = None) -> Any:
        return self.extra.get(key, default)


@dataclass
class Requirements:
    """What the buyer wants; None or False means no requirement."""

    max_capacity_kg: float | None = None  # washers and washer-dryers
    dryer_heat_pump_only: bool = False
    dishwasher_built_in_only: bool = False
    front_loading_only: bool = False


@dataclass
class DealConfig:
    max_pct_of_new: float = 50.0
    min_comparables: int = 5
    comparable_days: int = 60


@dataclass
class WebConfig:
    host: str = "127.0.0.1"
    port: int = 8787


@dataclass
class PhotoConfig:
    enabled: bool = False
    per_run_cap: int = 10
    min_similarity: float = 0.93  # different machines score up to about 0.92 with this model
    min_neighbours: int = 3


KNOWN_BRANDS = ("miele", "bosch")
UNKNOWN_YEAR_MODES = ("instant", "digest", "off")


@dataclass
class Alerts:
    price_drop_min_pct: float
    deal_threshold_pct: float
    quiet_hours: Any
    heartbeat_time: str
    unknown_year_mode: str = "instant"
    digest_hours: float = 3.0
    max_per_run: int = 0  # 0 = no limit; the rest stays visible with /deals
    only_deals: bool = False  # alert only listings rated as a good deal


@dataclass
class YearConfig:
    legacy_codes_too_old: bool = True
    eprel_enabled: bool = False


@dataclass
class Config:
    location: Location
    categories: dict[str, bool]
    filters: Filters
    sources: dict[str, SourceConfig]
    alerts: Alerts
    timezone: str
    data_dir: Path = Path("data")
    year: YearConfig = field(default_factory=YearConfig)
    brands: tuple[str, ...] = ("miele",)
    requirements: Requirements = field(default_factory=Requirements)
    deals: DealConfig = field(default_factory=DealConfig)
    web: WebConfig = field(default_factory=WebConfig)
    photos: PhotoConfig = field(default_factory=PhotoConfig)

    def enabled_types(self) -> list[str]:
        return [t for t in APPLIANCE_TYPES if self.categories.get(t)]


@dataclass
class Secrets:
    bot_token: str = field(repr=False)
    chat_id: str | None
    error_chat_id: str | None

    def __repr__(self) -> str:  # never show the token
        return f"Secrets(bot_token=***, chat_id={self.chat_id!r}, error_chat_id={self.error_chat_id!r})"


def _req(d: dict[str, Any], key: str, where: str) -> Any:
    if not isinstance(d, dict) or key not in d:
        raise ConfigError(f"missing '{key}' in {where}")
    return d[key]


def _num(v: Any, where: str, minimum: float | None = None) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ConfigError(f"{where} must be a number, got {v!r}")
    if minimum is not None and v < minimum:
        raise ConfigError(f"{where} must be >= {minimum}, got {v!r}")
    return float(v)


def _bool(v: Any, where: str) -> bool:
    if not isinstance(v, bool):
        raise ConfigError(f"{where} must be true or false, got {v!r}")
    return v


def parse_config(raw: dict[str, Any]) -> Config:
    if not isinstance(raw, dict):
        raise ConfigError("config root must be a mapping")

    loc = _req(raw, "location", "config")
    postcode = str(_req(loc, "postcode", "location"))
    if not re.fullmatch(r"\d{4}", postcode):
        raise ConfigError(f"location.postcode must be a 4-digit Belgian postcode, got {postcode!r}")
    location = Location(
        postcode=postcode,
        lat=_num(_req(loc, "lat", "location"), "location.lat"),
        lon=_num(_req(loc, "lon", "location"), "location.lon"),
        max_distance_km=_num(_req(loc, "max_distance_km", "location"), "location.max_distance_km", 1),
    )

    cats_raw = _req(raw, "categories", "config")
    categories: dict[str, bool] = {}
    for k, v in cats_raw.items():
        if k not in APPLIANCE_TYPES:
            raise ConfigError(f"unknown category {k!r}; expected one of {APPLIANCE_TYPES}")
        categories[k] = _bool(v, f"categories.{k}")

    f = _req(raw, "filters", "config")
    max_price = {}
    for k, v in (_req(f, "max_price_eur", "filters") or {}).items():
        if k not in APPLIANCE_TYPES:
            raise ConfigError(f"unknown type {k!r} in filters.max_price_eur")
        max_price[k] = _num(v, f"filters.max_price_eur.{k}", 0)
    excl = f.get("exclude_words") or []
    if not isinstance(excl, list) or not all(isinstance(w, str) for w in excl):
        raise ConfigError("filters.exclude_words must be a list of strings")
    min_year = int(_num(_req(f, "min_year", "filters"), "filters.min_year", 2000))
    filters = Filters(
        max_price_eur=max_price,
        min_price_eur=_num(f.get("min_price_eur", 0), "filters.min_price_eur", 0),
        min_year=min_year,
        send_unknown_year=_bool(f.get("send_unknown_year", True), "filters.send_unknown_year"),
        exclude_words=[w.lower() for w in excl],
    )

    sources: dict[str, SourceConfig] = {}
    for name, s in (_req(raw, "sources", "config") or {}).items():
        if not isinstance(s, dict):
            raise ConfigError(f"sources.{name} must be a mapping")
        extra = {k: v for k, v in s.items() if k not in ("enabled", "interval_min", "jitter_sec")}
        sources[name] = SourceConfig(
            enabled=_bool(s.get("enabled", False), f"sources.{name}.enabled"),
            interval_min=_num(s.get("interval_min", 10), f"sources.{name}.interval_min", 1),
            jitter_sec=_num(s.get("jitter_sec", 0), f"sources.{name}.jitter_sec", 0),
            extra=extra,
        )

    a = _req(raw, "alerts", "config")
    hb = str(a.get("heartbeat_time", "09:00"))
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", hb):
        raise ConfigError(f"alerts.heartbeat_time must be HH:MM, got {hb!r}")
    mode = str(a.get("unknown_year_mode", "instant"))
    if mode not in UNKNOWN_YEAR_MODES:
        raise ConfigError(f"alerts.unknown_year_mode must be one of {UNKNOWN_YEAR_MODES}, got {mode!r}")
    alerts = Alerts(
        price_drop_min_pct=_num(a.get("price_drop_min_pct", 10), "alerts.price_drop_min_pct", 0),
        deal_threshold_pct=_num(a.get("deal_threshold_pct", 75), "alerts.deal_threshold_pct", 0),
        quiet_hours=a.get("quiet_hours"),
        heartbeat_time=hb,
        unknown_year_mode=mode,
        digest_hours=_num(a.get("digest_hours", 3), "alerts.digest_hours", 0.25),
        max_per_run=int(_num(a.get("max_per_run", 0), "alerts.max_per_run", 0)),
        only_deals=_bool(a.get("only_deals", False), "alerts.only_deals"),
    )

    y = raw.get("year") or {}
    ys = raw.get("year_sources") or {}
    year_cfg = YearConfig(
        legacy_codes_too_old=_bool(y.get("legacy_codes_too_old", True), "year.legacy_codes_too_old"),
        eprel_enabled=_bool((ys.get("eprel") or {}).get("enabled", False), "year_sources.eprel.enabled"),
    )

    brands_raw = raw.get("brands", ["miele"])
    if not isinstance(brands_raw, list) or not brands_raw or any(b not in KNOWN_BRANDS for b in brands_raw):
        raise ConfigError(f"brands must be a non-empty list out of {KNOWN_BRANDS}, got {brands_raw!r}")
    rq = raw.get("requirements") or {}
    cap_kg = rq.get("max_capacity_kg")
    requirements = Requirements(
        max_capacity_kg=None if cap_kg is None else _num(cap_kg, "requirements.max_capacity_kg", 1),
        dryer_heat_pump_only=_bool(rq.get("dryer_heat_pump_only", False), "requirements.dryer_heat_pump_only"),
        dishwasher_built_in_only=_bool(rq.get("dishwasher_built_in_only", False),
                                       "requirements.dishwasher_built_in_only"),
        front_loading_only=_bool(rq.get("front_loading_only", False), "requirements.front_loading_only"),
    )
    d = raw.get("deals") or {}
    deals = DealConfig(
        max_pct_of_new=_num(d.get("max_pct_of_new", 50), "deals.max_pct_of_new", 1),
        min_comparables=int(_num(d.get("min_comparables", 5), "deals.min_comparables", 1)),
        comparable_days=int(_num(d.get("comparable_days", 60), "deals.comparable_days", 1)),
    )
    w = raw.get("web") or {}
    web = WebConfig(host=str(w.get("host", "127.0.0.1")), port=int(_num(w.get("port", 8787), "web.port", 1)))
    ph = raw.get("photos") or {}
    photos = PhotoConfig(
        enabled=_bool(ph.get("enabled", False), "photos.enabled"),
        per_run_cap=int(_num(ph.get("per_run_cap", 10), "photos.per_run_cap", 0)),
        min_similarity=_num(ph.get("min_similarity", 0.93), "photos.min_similarity", 0),
        min_neighbours=int(_num(ph.get("min_neighbours", 3), "photos.min_neighbours", 1)),
    )

    tz = str(raw.get("timezone", "Europe/Brussels"))
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(tz)
    except Exception as e:  # noqa: BLE001
        raise ConfigError(f"unknown timezone {tz!r}") from e

    return Config(location, categories, filters, sources, alerts, tz, Path(raw.get("data_dir", "data")), year_cfg,
                  tuple(brands_raw), requirements, deals, web, photos)


def load_config(path: str | Path = "config.yaml") -> Config:
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"config file not found: {p}")
    with p.open(encoding="utf-8") as fh:
        return parse_config(yaml.safe_load(fh))


def load_secrets(env_file: str | Path | None = ".env", require_chat: bool = False) -> Secrets:
    if env_file and Path(env_file).exists():
        load_dotenv(env_file, override=False)
    token = (os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    register_secret(token)
    if not token:
        raise ConfigError("TELEGRAM_BOT_TOKEN is not set (put it in .env)")
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token):
        raise ConfigError("TELEGRAM_BOT_TOKEN does not look like a bot token")
    chat = (os.environ.get("TELEGRAM_CHAT_ID") or "").strip() or None
    err_chat = (os.environ.get("TELEGRAM_ERROR_CHAT_ID") or "").strip() or None
    if require_chat and not chat:
        raise ConfigError("TELEGRAM_CHAT_ID is not set; run scripts/get_chat_id.py first")
    return Secrets(token, chat, err_chat)
