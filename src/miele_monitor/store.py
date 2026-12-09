"""SQLite persistence: listings, price history, runs, runtime settings, model evidence and overrides.

One connection, WAL mode, used from the single asyncio thread. Schema changes go through
MIGRATIONS (append only); schema_version holds the applied count. Seller names, phone numbers
and profile links are never stored; neither are raw responses.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from miele_monitor.year import Observation

MIGRATIONS: list[str] = [
    # 1: initial schema
    """
    CREATE TABLE listings (
        source TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        url TEXT NOT NULL,
        title TEXT NOT NULL,
        type TEXT,
        model_code TEXT,
        year_status TEXT,
        year_value INTEGER,
        year_reason TEXT,
        price_eur REAL,
        price_type TEXT,
        location TEXT,
        distance_km REAL,
        first_seen TEXT NOT NULL,
        last_seen TEXT NOT NULL,
        first_price_eur REAL,
        last_price_eur REAL,
        notified_at TEXT,
        notified_price_eur REAL,
        alert_pending TEXT,
        alert_old_price_eur REAL,
        active INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (source, listing_id)
    );
    CREATE INDEX listings_model ON listings(model_code);
    CREATE INDEX listings_last_seen ON listings(last_seen);
    CREATE TABLE price_history (
        source TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        price_eur REAL,
        seen_at TEXT NOT NULL
    );
    CREATE INDEX price_history_key ON price_history(source, listing_id);
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        fetched INTEGER NOT NULL DEFAULT 0,
        new INTEGER NOT NULL DEFAULT 0,
        alerted INTEGER NOT NULL DEFAULT 0,
        legacy_dropped INTEGER NOT NULL DEFAULT 0,
        error TEXT
    );
    CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE model_evidence (
        model_code TEXT NOT NULL,
        year INTEGER NOT NULL,
        year_kind TEXT NOT NULL CHECK (year_kind IN ('built', 'bought', 'age')),
        source TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        seen_at TEXT NOT NULL,
        UNIQUE (model_code, source, listing_id, year_kind, year)
    );
    CREATE TABLE model_overrides (
        model_code TEXT PRIMARY KEY,
        year_min INTEGER,
        year_max INTEGER,
        note TEXT,
        set_at TEXT NOT NULL
    );
    CREATE TABLE alerts_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        price_eur REAL,
        sent_at TEXT NOT NULL,
        summary TEXT NOT NULL
    );
    CREATE TABLE digest_queue (
        source TEXT NOT NULL,
        listing_id TEXT NOT NULL,
        queued_at TEXT NOT NULL,
        PRIMARY KEY (source, listing_id)
    );
    CREATE TABLE error_log (key TEXT PRIMARY KEY, last_sent TEXT NOT NULL);
    """,
]

PRUNE_AFTER = timedelta(days=180)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


@dataclass
class StoredListing:
    source: str
    listing_id: str
    first_price_eur: float | None
    last_price_eur: float | None
    notified_at: str | None
    notified_price_eur: float | None
    alert_pending: str | None
    alert_old_price_eur: float | None

    @property
    def reference_price(self) -> float | None:
        """Price drops are measured against the last alerted price, else the first seen price."""
        return self.notified_price_eur if self.notified_at else self.first_price_eur


class Store:
    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.migrate()

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------ schema

    def schema_version(self) -> int:
        self.db.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        row = self.db.execute("SELECT version FROM schema_version").fetchone()
        return int(row[0]) if row else 0

    def migrate(self) -> None:
        current = self.schema_version()
        for i, sql in enumerate(MIGRATIONS[current:], start=current + 1):
            with self.tx():  # one transaction per migration; statements contain no literal semicolons
                for stmt in [s.strip() for s in sql.split(";") if s.strip()]:
                    self.db.execute(stmt)
                self.db.execute("DELETE FROM schema_version")
                self.db.execute("INSERT INTO schema_version (version) VALUES (?)", (i,))

    class _Tx:
        def __init__(self, db: sqlite3.Connection) -> None:
            self.db = db

        def __enter__(self) -> sqlite3.Connection:
            self.db.execute("BEGIN")
            return self.db

        def __exit__(self, exc_type: Any, *_: Any) -> None:
            self.db.execute("ROLLBACK" if exc_type else "COMMIT")

    def tx(self) -> "Store._Tx":
        return Store._Tx(self.db)

    # ------------------------------------------------------------ settings

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        self.db.execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, json.dumps(value)))

    def del_setting(self, key: str) -> None:
        self.db.execute("DELETE FROM settings WHERE key = ?", (key,))

    def is_seeded(self, source: str) -> bool:
        return bool(self.get_setting(f"seeded:{source}", False))

    def mark_seeded(self, source: str) -> None:
        self.set_setting(f"seeded:{source}", True)

    # ------------------------------------------------------------ listings

    def exists(self, source: str, listing_id: str) -> bool:
        return self.db.execute("SELECT 1 FROM listings WHERE source = ? AND listing_id = ?",
                               (source, listing_id)).fetchone() is not None

    def get(self, source: str, listing_id: str) -> StoredListing | None:
        r = self.db.execute(
            "SELECT source, listing_id, first_price_eur, last_price_eur, notified_at, notified_price_eur, "
            "alert_pending, alert_old_price_eur FROM listings WHERE source = ? AND listing_id = ?",
            (source, listing_id)).fetchone()
        return StoredListing(**dict(r)) if r else None

    def upsert_listing(self, *, source: str, listing_id: str, url: str, title: str, type_: str | None,
                       model_code: str | None, year_status: str | None, year_value: int | None,
                       year_reason: str | None, price_eur: float | None, price_type: str, location: str,
                       distance_km: float | None, now: datetime) -> bool:
        """Insert or refresh a listing; returns True when it is new. Records price changes."""
        ts = iso(now)
        prev = self.get(source, listing_id)
        with self.tx():
            if prev is None:
                self.db.execute(
                    "INSERT INTO listings (source, listing_id, url, title, type, model_code, year_status, "
                    "year_value, year_reason, price_eur, price_type, location, distance_km, first_seen, last_seen, "
                    "first_price_eur, last_price_eur) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (source, listing_id, url, title[:300], type_, model_code, year_status, year_value, year_reason,
                     price_eur, price_type, location[:120], distance_km, ts, ts, price_eur, price_eur))
                self.db.execute("INSERT INTO price_history (source, listing_id, price_eur, seen_at) VALUES (?,?,?,?)",
                                (source, listing_id, price_eur, ts))
                return True
            self.db.execute(
                "UPDATE listings SET url=?, title=?, type=?, model_code=?, year_status=?, year_value=?, year_reason=?, "
                "price_eur=?, price_type=?, location=?, distance_km=?, last_seen=?, last_price_eur=?, active=1 "
                "WHERE source=? AND listing_id=?",
                (url, title[:300], type_, model_code, year_status, year_value, year_reason, price_eur, price_type,
                 location[:120], distance_km, ts, price_eur, source, listing_id))
            if price_eur != prev.last_price_eur:
                self.db.execute("INSERT INTO price_history (source, listing_id, price_eur, seen_at) VALUES (?,?,?,?)",
                                (source, listing_id, price_eur, ts))
        return False

    def set_pending(self, source: str, listing_id: str, kind: str | None, old_price: float | None = None) -> None:
        self.db.execute("UPDATE listings SET alert_pending=?, alert_old_price_eur=? WHERE source=? AND listing_id=?",
                        (kind, old_price, source, listing_id))

    def pending(self, source: str) -> list[tuple[str, str, float | None]]:
        return [(r[0], r[1], r[2]) for r in self.db.execute(
            "SELECT listing_id, alert_pending, alert_old_price_eur FROM listings "
            "WHERE source=? AND alert_pending IS NOT NULL", (source,))]

    def mark_notified(self, source: str, listing_id: str, kind: str, price: float | None, summary: str,
                      now: datetime, log: bool = True) -> None:
        with self.tx():
            self.db.execute("UPDATE listings SET notified_at=?, notified_price_eur=?, alert_pending=NULL, "
                            "alert_old_price_eur=NULL WHERE source=? AND listing_id=?",
                            (iso(now), price, source, listing_id))
            if log:
                self.db.execute("INSERT INTO alerts_log (source, listing_id, kind, price_eur, sent_at, summary) "
                                "VALUES (?,?,?,?,?,?)", (source, listing_id, kind, price, iso(now), summary[:500]))

    def last_alerts(self, n: int) -> list[sqlite3.Row]:
        return list(self.db.execute("SELECT * FROM alerts_log ORDER BY id DESC LIMIT ?", (max(1, min(n, 50)),)))

    def count_listings(self, source: str | None = None) -> int:
        if source:
            return self.db.execute("SELECT COUNT(*) FROM listings WHERE source=?", (source,)).fetchone()[0]
        return self.db.execute("SELECT COUNT(*) FROM listings").fetchone()[0]

    def prices(self, type_: str, model_code: str | None, since: datetime) -> list[float]:
        """Observed prices for deal scoring (M7). Placeholders 0/1 and missing prices never count."""
        q = ("SELECT h.price_eur FROM price_history h JOIN listings l USING (source, listing_id) "
             "WHERE l.type = ? AND h.seen_at >= ? AND h.price_eur > 1")
        args: list[Any] = [type_, iso(since)]
        if model_code:
            q += " AND l.model_code = ?"
            args.append(model_code)
        return [r[0] for r in self.db.execute(q, args)]

    def prune(self, now: datetime) -> int:
        cutoff = iso(now - PRUNE_AFTER)
        with self.tx():
            self.db.execute("UPDATE listings SET active=0 WHERE last_seen < ?", (iso(now - timedelta(days=30)),))
            old = self.db.execute("SELECT source, listing_id FROM listings WHERE active=0 AND last_seen < ?",
                                  (cutoff,)).fetchall()
            for s, i in old:
                self.db.execute("DELETE FROM price_history WHERE source=? AND listing_id=?", (s, i))
                self.db.execute("DELETE FROM digest_queue WHERE source=? AND listing_id=?", (s, i))
            self.db.execute("DELETE FROM listings WHERE active=0 AND last_seen < ?", (cutoff,))
            self.db.execute("DELETE FROM alerts_log WHERE sent_at < ?", (cutoff,))
        return len(old)

    # ------------------------------------------------------------ runs

    def start_run(self, source: str, now: datetime) -> int:
        cur = self.db.execute("INSERT INTO runs (source, started_at) VALUES (?, ?)", (source, iso(now)))
        return int(cur.lastrowid or 0)

    def finish_run(self, run_id: int, now: datetime, *, fetched: int = 0, new: int = 0, alerted: int = 0,
                   legacy_dropped: int = 0, error: str | None = None) -> None:
        self.db.execute("UPDATE runs SET finished_at=?, fetched=?, new=?, alerted=?, legacy_dropped=?, error=? "
                        "WHERE id=?", (iso(now), fetched, new, alerted, legacy_dropped, error, run_id))

    def add_alerted(self, run_id: int, n: int) -> None:
        self.db.execute("UPDATE runs SET alerted = alerted + ? WHERE id=?", (n, run_id))

    def last_run(self, source: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM runs WHERE source=? ORDER BY id DESC LIMIT 1", (source,)).fetchone()

    def run_totals(self, source: str, since: datetime) -> dict[str, int]:
        r = self.db.execute(
            "SELECT COUNT(*) runs, COALESCE(SUM(fetched),0) fetched, COALESCE(SUM(new),0) new, "
            "COALESCE(SUM(alerted),0) alerted, COALESCE(SUM(legacy_dropped),0) legacy, "
            "COALESCE(SUM(error IS NOT NULL),0) errors FROM runs WHERE source=? AND started_at >= ?",
            (source, iso(since))).fetchone()
        return dict(r)

    # ------------------------------------------------------------ model evidence and overrides

    def add_evidence(self, obs: Observation, now: datetime) -> bool:
        cur = self.db.execute(
            "INSERT OR IGNORE INTO model_evidence (model_code, year, year_kind, source, listing_id, seen_at) "
            "VALUES (?,?,?,?,?,?)", (obs.model_code, obs.year, obs.kind, obs.source, obs.listing_id, iso(now)))
        return cur.rowcount > 0

    def observations(self, model_code: str) -> list[Observation]:
        return [Observation(r[0], r[1], r[2], r[3], r[4]) for r in self.db.execute(
            "SELECT model_code, year, year_kind, source, listing_id FROM model_evidence WHERE model_code=?",
            (model_code,))]

    def evidence_count(self) -> int:
        return self.db.execute("SELECT COUNT(*) FROM model_evidence").fetchone()[0]

    def set_override(self, code: str, year_min: int | None, year_max: int | None, note: str, now: datetime) -> None:
        self.db.execute(
            "INSERT INTO model_overrides (model_code, year_min, year_max, note, set_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(model_code) DO UPDATE SET year_min=excluded.year_min, year_max=excluded.year_max, "
            "note=excluded.note, set_at=excluded.set_at", (code, year_min, year_max, note[:200], iso(now)))

    def del_override(self, code: str) -> bool:
        return self.db.execute("DELETE FROM model_overrides WHERE model_code=?", (code,)).rowcount > 0

    def overrides(self) -> dict[str, tuple[int | None, int | None]]:
        return {r[0]: (r[1], r[2]) for r in self.db.execute("SELECT model_code, year_min, year_max FROM model_overrides")}

    def model_counts(self) -> list[tuple[str, int]]:
        return [(r[0], r[1]) for r in self.db.execute(
            "SELECT model_code, COUNT(*) n FROM listings WHERE model_code IS NOT NULL "
            "AND COALESCE(year_reason, '') NOT LIKE 'legacy%' GROUP BY model_code ORDER BY n DESC, model_code")]

    # ------------------------------------------------------------ digest and error dedup

    def queue_digest(self, source: str, listing_id: str, now: datetime) -> None:
        self.db.execute("INSERT OR IGNORE INTO digest_queue (source, listing_id, queued_at) VALUES (?,?,?)",
                        (source, listing_id, iso(now)))

    def digest_items(self) -> list[sqlite3.Row]:
        return list(self.db.execute(
            "SELECT l.* FROM digest_queue q JOIN listings l USING (source, listing_id) ORDER BY q.queued_at"))

    def clear_digest(self) -> None:
        self.db.execute("DELETE FROM digest_queue")

    def error_due(self, key: str, now: datetime, every: timedelta = timedelta(hours=1)) -> bool:
        r = self.db.execute("SELECT last_sent FROM error_log WHERE key=?", (key,)).fetchone()
        return r is None or now - datetime.fromisoformat(r[0]) >= every

    def error_sent(self, key: str, now: datetime) -> None:
        self.db.execute("INSERT INTO error_log (key, last_sent) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET last_sent=excluded.last_sent", (key, iso(now)))

    def iter_rows(self, sql: str, args: tuple[Any, ...] = ()) -> Iterator[sqlite3.Row]:
        yield from self.db.execute(sql, args)
