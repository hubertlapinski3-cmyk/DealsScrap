"""Entrypoint.

python -m miele_monitor               run 24/7 (scheduler, Telegram commands, heartbeat)
python -m miele_monitor --once        run every enabled source once, send alerts, exit
python -m miele_monitor --seed-only   store current listings without alerting, exit
python -m miele_monitor --dry-run     run sources once, print would-be alerts, send and store nothing
python -m miele_monitor --web         local server for the browser add-on and the sorted list
python -m miele_monitor --check       validate config, models.yaml and secrets, exit
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from miele_monitor.config import Config, ConfigError, Secrets, load_config, load_secrets
from miele_monitor.logsetup import setup_logging
from miele_monitor.year import ModelTable, ModelTableError, load_model_table

log = logging.getLogger("miele_monitor")


def build_sources(cfg: Config, store):  # noqa: ANN001, ANN201
    from miele_monitor.sources.base import Source
    from miele_monitor.sources.tweedehands import TweedehandsSource

    sources: dict[str, Source] = {}
    tw = cfg.sources.get("tweedehands")
    if tw and tw.enabled:
        src = TweedehandsSource(cfg, seen=store.exists)
        src.radius_km = lambda: store.get_setting("radius_km")
        sources[src.name] = src
    fb = cfg.sources.get("facebook")
    if fb and fb.enabled:
        log.warning("sources.facebook.enabled is true, but there is no unattended Facebook source; use the browser add-on (extension/)")
    return sources


def build_dealer(cfg: Config, store):  # noqa: ANN001, ANN201
    from miele_monitor.deals import Dealer, load_prices

    return Dealer(load_prices(), store, cfg.deals, cfg.requirements.dishwasher_built_in_only)


def build_photos(cfg: Config, store):  # noqa: ANN001, ANN201
    from miele_monitor.photos import PhotoReader, load_engine

    engine = load_engine(cfg.photos)
    return PhotoReader(engine, store, cfg.photos) if engine else None


async def run_service(cfg: Config, table: ModelTable, secrets: Secrets, mode: str) -> int:
    from miele_monitor.monitor import Notifier
    from miele_monitor.notify import TelegramClient
    from miele_monitor.phone import PhoneAssistant
    from miele_monitor.service import Service
    from miele_monitor.store import Store
    from miele_monitor.web import App

    store = Store(cfg.data_dir / "monitor.db")
    tg = TelegramClient(secrets.bot_token)
    notifier = Notifier(store, cfg, tg, secrets.chat_id, secrets.error_chat_id)
    sources = build_sources(cfg, store)
    if not sources and mode != "service":
        log.error("no source is enabled in config.yaml")
        return 2
    if not sources:
        log.info("no source enabled: only the Telegram bot runs")
    dealer, photos = build_dealer(cfg, store), build_photos(cfg, store)
    svc = Service(cfg, table, store, notifier, sources, tg=tg, chat_id=secrets.chat_id,
                  dealer=dealer, photos=photos, phone=PhoneAssistant(App(cfg, table, store, photos, dealer)))
    if mode == "service":
        svc.install_signal_handlers()
        log.info("started: sources=%s", list(sources))
        await svc.run()
        return 0
    try:
        for name in sources:
            out = await svc.run_once(name, manual=True, seed_only=(mode == "seed"))
            if out is None:
                log.error("%s: run failed (see log)", name)
            elif mode == "seed":
                log.info("%s: stored %d listings without alerts", name, out.fetched)
            else:
                log.info("%s: fetched %d, new %d, %d alerts", name, out.fetched, out.new, len(out.alerts))
        if mode == "once":
            await notifier.flush_digest()
    finally:
        await svc.shutdown()
    return 0


def cli(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="miele_monitor")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--env", default=".env")
    ap.add_argument("--models", default="models.yaml")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--dry-run", action="store_true", help="run all sources once, print would-be alerts, send nothing")
    g.add_argument("--once", action="store_true", help="run every enabled source once, send alerts, exit")
    g.add_argument("--seed-only", action="store_true", help="store current listings without alerting, exit")
    g.add_argument("--check", action="store_true", help="validate config and secrets, then exit")
    g.add_argument("--web", action="store_true", help="run the local server for the browser add-on")
    ap.add_argument("--fixtures", type=Path, help="with --dry-run: read saved responses instead of the network")
    ap.add_argument("--show-dropped", action="store_true", help="with --dry-run: also list dropped listings")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args(argv)

    level = logging.DEBUG if args.debug else logging.WARNING if args.dry_run else logging.INFO
    try:
        cfg = load_config(args.config)
        table = load_model_table(args.models)
    except (ConfigError, ModelTableError) as e:
        setup_logging(level=level)
        log.error("config error: %s", e)
        return 2
    setup_logging(None if (args.dry_run or args.check) else cfg.data_dir, level=level)
    if args.dry_run:
        from miele_monitor.dryrun import dry_run

        return asyncio.run(dry_run(cfg, table, args.fixtures, args.show_dropped))
    if args.web:
        from miele_monitor.web import serve

        return serve(cfg, table)
    try:
        secrets = load_secrets(args.env, require_chat=not args.check)
    except ConfigError as e:
        log.error("secrets error: %s", e)
        return 2
    if args.check:
        log.info("config ok: types=%s, sources=%s, models=%d entries, %r", cfg.enabled_types(),
                 [n for n, s in cfg.sources.items() if s.enabled], len(table.entries), secrets)
        return 0
    mode = "once" if args.once else "seed" if args.seed_only else "service"
    return asyncio.run(run_service(cfg, table, secrets, mode))
