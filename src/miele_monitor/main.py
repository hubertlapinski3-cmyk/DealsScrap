"""Entrypoint. The scheduler loop arrives in M5; M1 validates config and secrets."""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

from miele_monitor.config import ConfigError, load_config, load_secrets
from miele_monitor.logsetup import setup_logging
from miele_monitor.year import ModelTableError, load_model_table

log = logging.getLogger("miele_monitor")


def cli(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="miele_monitor")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--env", default=".env")
    ap.add_argument("--dry-run", action="store_true", help="run all sources once, print would-be alerts, send nothing")
    ap.add_argument("--check", action="store_true", help="validate config and secrets, then exit")
    ap.add_argument("--models", default="models.yaml")
    ap.add_argument("--fixtures", type=Path, help="with --dry-run: read saved responses instead of the network")
    ap.add_argument("--show-dropped", action="store_true", help="with --dry-run: also list dropped listings")
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args(argv)

    setup_logging(level=logging.DEBUG if args.debug else logging.WARNING if args.dry_run else logging.INFO)
    try:
        cfg = load_config(args.config)
        models = load_model_table(args.models)
    except (ConfigError, ModelTableError) as e:
        log.error("config error: %s", e)
        return 2
    if args.dry_run:
        from miele_monitor.dryrun import dry_run

        return asyncio.run(dry_run(cfg, models, args.fixtures, args.show_dropped))
    if args.check:
        try:
            secrets = load_secrets(args.env)
        except ConfigError as e:
            log.error("secrets error: %s", e)
            return 2
        log.info("config ok: types=%s, sources=%s, %r", cfg.enabled_types(),
                 [n for n, s in cfg.sources.items() if s.enabled], secrets)
        return 0
    log.error("service mode is not implemented yet (milestone M5)")
    return 1
