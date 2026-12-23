"""Telegram command handling. Accepts commands only from TELEGRAM_CHAT_ID.

handle() takes a chat id and the message text and returns the HTML reply (or None for ignored
messages). Commands that need the running service (/runnow, /rescan, /test, /resume of an error
pause) also queue an action in `actions`, which the service executes after replying.
Runtime changes persist in the settings and model_overrides tables and override config.yaml.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable

from miele_monitor.config import Config
from miele_monitor.models import APPLIANCE_TYPES
from miele_monitor.notify import esc
from miele_monitor.store import Store
from miele_monitor.year import ModelKnowledge, ModelTable

log = logging.getLogger(__name__)

HELP = (
    "Envoie une capture Marketplace, une photo de plaque ou le texte d'une annonce : je réponds avec l'année, "
    "le prix neuf et la note.\n/deals [lave-linge|seche-linge|lave-vaisselle] : les meilleurs deals\n"
    "/cherche : chercher maintenant · /pause : arrêter la recherche · /resume : la reprendre\n\n"
    "<b>Commands</b>\n"
    "/status · /last [n] · /test · /help\n"
    "/pause [source|all] · /resume [source|all] · /runnow [source]\n"
    "/maxprice &lt;type&gt; &lt;eur&gt; · /radius &lt;km&gt;\n"
    "/unknown instant|digest|off\n"
    "/setyear &lt;MODEL&gt; &lt;year_min&gt; [year_max] [note] · /delyear &lt;MODEL&gt; · /models\n"
    "/rescan (alert stored listings of the last 7 days that now pass)"
)


@dataclass
class SourceStatus:
    """Live per-source state the service adds to /status (health, schedule)."""

    paused_until: datetime | None = None
    last_error: str | None = None
    next_run: datetime | None = None


class CommandHandler:
    def __init__(self, store: Store, cfg: Config, table: ModelTable, chat_id: str | None, *,
                 sources: list[str],
                 live_status: Callable[[str], SourceStatus] | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.store = store
        self.cfg = cfg
        self.table = table
        self.chat_id = str(chat_id) if chat_id else None
        self.sources = sources
        self.live_status = live_status
        self.now = now
        self.actions: list[tuple[str, list[str]]] = []

    def pop_actions(self) -> list[tuple[str, list[str]]]:
        a, self.actions = self.actions, []
        return a

    # ------------------------------------------------------------ helpers

    def is_paused(self, source: str) -> bool:
        return bool(self.store.get_setting(f"paused:{source}", False))

    def _targets(self, arg: str | None) -> list[str] | str:
        if not arg or arg == "all":
            return list(self.sources)
        if arg in self.sources:
            return [arg]
        return f"unknown source {esc(arg)}; one of: {', '.join(self.sources)}, all"

    # ------------------------------------------------------------ dispatch

    def handle(self, chat_id: object, text: str) -> str | None:
        if self.chat_id is None or str(chat_id) != self.chat_id:
            log.debug("ignored message from chat %s", chat_id)
            return None  # not our chat: ignore silently
        text = (text or "").strip()
        if not text.startswith("/"):
            return None
        parts = text.split()
        cmd = parts[0].split("@", 1)[0].lower()
        args = parts[1:]
        fn = {
            "/start": self.cmd_help, "/help": self.cmd_help, "/status": self.cmd_status, "/pause": self.cmd_pause,
            "/resume": self.cmd_resume, "/last": self.cmd_last, "/maxprice": self.cmd_maxprice,
            "/radius": self.cmd_radius, "/unknown": self.cmd_unknown, "/test": self.cmd_test,
            "/setyear": self.cmd_setyear, "/delyear": self.cmd_delyear, "/models": self.cmd_models,
            "/rescan": self.cmd_rescan, "/runnow": self.cmd_runnow, "/cherche": self.cmd_runnow,
        }.get(cmd)
        if fn is None:
            return f"Unknown command {esc(cmd)}.\n{HELP}"
        return fn(args)

    def cmd_help(self, args: list[str]) -> str:
        return HELP

    def cmd_status(self, args: list[str]) -> str:
        now = self.now()
        lines = ["<b>Status</b>"]
        for s in self.sources:
            last = self.store.last_run(s)
            tot = self.store.run_totals(s, now - timedelta(hours=24))
            state = "paused (command)" if self.is_paused(s) else "active"
            live = self.live_status(s) if self.live_status else None
            if live and live.paused_until and live.paused_until > now:
                state = f"paused after errors until {live.paused_until.astimezone().strftime('%H:%M')}"
            lines.append(f"\n<b>{esc(s)}</b>: {esc(state)}")
            if last:
                when = datetime.fromisoformat(last["started_at"]).astimezone().strftime("%d/%m %H:%M")
                res = f"error: {last['error']}" if last["error"] else (
                    f"fetched {last['fetched']}, new {last['new']}, alerted {last['alerted']}, "
                    f"legacy dropped {last['legacy_dropped']}")
                lines.append(f"last run {esc(when)}: {esc(res)}")
            else:
                lines.append("no runs yet")
            lines.append(f"24 h: {tot['runs']} runs, {tot['fetched']} fetched, {tot['new']} new, "
                         f"{tot['alerted']} alerted, {tot['legacy']} legacy dropped, {tot['errors']} errors")
            if live and live.next_run:
                lines.append(f"next run {live.next_run.astimezone().strftime('%H:%M')}")
        ov = []
        for t in APPLIANCE_TYPES:
            v = self.store.get_setting(f"max_price:{t}")
            if v is not None:
                ov.append(f"max {t} €{v:.0f}")
        if (r := self.store.get_setting("radius_km")) is not None:
            ov.append(f"radius {r:.0f} km")
        if (m := self.store.get_setting("unknown_year_mode")) is not None:
            ov.append(f"unknown-year alerts {m}")
        lines.append(f"\n{self.store.count_listings()} listings stored, {self.store.evidence_count()} evidence rows")
        if ov:
            lines.append("overrides: " + esc(", ".join(ov)))
        return "\n".join(lines)

    def cmd_pause(self, args: list[str]) -> str:
        t = self._targets(args[0] if args else None)
        if isinstance(t, str):
            return t
        for s in t:
            self.store.set_setting(f"paused:{s}", True)
        return f"paused: {esc(', '.join(t))}. {self._state_line()}"

    def cmd_resume(self, args: list[str]) -> str:
        t = self._targets(args[0] if args else None)
        if isinstance(t, str):
            return t
        for s in t:
            self.store.del_setting(f"paused:{s}")
        self.actions.append(("resume", list(t)))  # the service also clears an error pause
        return f"resumed: {esc(', '.join(t))}. {self._state_line()}"

    def _state_line(self) -> str:
        return "Now: " + ", ".join(f"{s} {'paused' if self.is_paused(s) else 'active'}" for s in self.sources)

    def cmd_last(self, args: list[str]) -> str:
        n = int(args[0]) if args and args[0].isdigit() else 5
        rows = self.store.last_alerts(n)
        if not rows:
            return "no alerts yet"
        out = [f"<b>Last {len(rows)} alerts</b>"]
        for r in rows:
            when = datetime.fromisoformat(r["sent_at"]).astimezone().strftime("%d/%m %H:%M")
            out.append(f"{esc(when)} [{esc(r['kind'])}] {esc(r['summary'])}")
        return "\n".join(out)

    def cmd_maxprice(self, args: list[str]) -> str:
        if len(args) != 2 or args[0] not in APPLIANCE_TYPES or not re.fullmatch(r"\d{1,5}", args[1]):
            return f"usage: /maxprice &lt;type&gt; &lt;eur&gt;, type one of {', '.join(APPLIANCE_TYPES)}"
        self.store.set_setting(f"max_price:{args[0]}", float(args[1]))
        return f"max price for {esc(args[0])}: €{int(args[1])} (config: €{self.cfg.filters.max_price_eur.get(args[0], 0):.0f})"

    def cmd_radius(self, args: list[str]) -> str:
        if len(args) != 1 or not re.fullmatch(r"\d{1,3}", args[0]) or int(args[0]) < 1:
            return "usage: /radius &lt;km&gt; (1-999)"
        self.store.set_setting("radius_km", float(args[0]))
        return (f"radius: {int(args[0])} km around {esc(self.cfg.location.postcode)} "
                "(server-side search radius and local filter, from the next run)")

    def cmd_unknown(self, args: list[str]) -> str:
        a = args[0].lower() if args else ""
        if a == "on":
            a = "instant"
        if a in ("instant", "digest", "off"):
            self.store.set_setting("unknown_year_mode", a)
            extra = f", every {self.store.get_setting('digest_hours', self.cfg.alerts.digest_hours):g} h" \
                if a == "digest" else ""
            return f"unknown-year alerts: {a}{extra}"
        cur = self.store.get_setting("unknown_year_mode", self.cfg.alerts.unknown_year_mode)
        return f"usage: /unknown instant|digest|off (now: {esc(cur)})"

    def cmd_test(self, args: list[str]) -> str:
        self.actions.append(("test", []))
        return "sending two sample alerts"

    def cmd_rescan(self, args: list[str]) -> str:
        self.actions.append(("rescan", []))
        return "rescanning stored listings of the last 7 days"

    def cmd_runnow(self, args: list[str]) -> str:
        t = self._targets(args[0] if args else None)
        if isinstance(t, str):
            return t
        self.actions.append(("runnow", list(t)))
        return f"running now: {esc(', '.join(t))}"

    def cmd_setyear(self, args: list[str]) -> str:
        usage = "usage: /setyear &lt;MODEL&gt; &lt;year_min|-&gt; [year_max|-] [note]"
        if len(args) < 2:
            return usage
        code = re.sub(r"[\s-]", "", args[0]).upper()
        if not re.fullmatch(r"[A-Z]{1,4}\d[A-Z0-9]{1,8}", code):
            return f"not a model code: {esc(args[0])}"

        def year(s: str) -> int | None | str:
            if s == "-":
                return None
            return int(s) if re.fullmatch(r"(19|20)\d\d", s) else "bad"

        lo = year(args[1])
        hi: int | None | str = None
        rest = args[2:]
        if rest and re.fullmatch(r"(19|20)\d\d|-", rest[0]):
            hi = year(rest[0])
            rest = rest[1:]
        if lo == "bad" or hi == "bad" or (lo is None and hi is None):
            return usage
        if isinstance(lo, int) and isinstance(hi, int) and hi < lo:
            return "year_max is before year_min"
        self.store.set_override(code, lo, hi, " ".join(rest), self.now())  # type: ignore[arg-type]
        rng = f"{lo or '?'}-{hi or ''}"
        return f"{esc(code)}: built {esc(rng)} (manual, overrides models.yaml)"

    def cmd_delyear(self, args: list[str]) -> str:
        if len(args) != 1:
            return "usage: /delyear &lt;MODEL&gt;"
        code = re.sub(r"[\s-]", "", args[0]).upper()
        return f"removed {esc(code)}" if self.store.del_override(code) else f"no override for {esc(code)}"

    def cmd_models(self, args: list[str]) -> str:
        know = ModelKnowledge(self.table, self.store.overrides(), self.store)
        rows = [(c, n) for c, n in self.store.model_counts() if know.verified_range(c) is None][:15]
        if not rows:
            return "no unverified model codes seen yet"
        return "<b>Most seen model codes without a verified year</b>\n" + "\n".join(
            f"{esc(c)} × {n}" for c, n in rows) + "\n\nSet one with /setyear &lt;MODEL&gt; &lt;year_min&gt; [year_max]"
