"""SQLite ledger: append-only event log, equity samples, cycles, and the engine's resumable state."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, t REAL, kind TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS samples (id INTEGER PRIMARY KEY, t REAL, equity REAL, purse REAL, realized REAL,
                                    position INTEGER, mark REAL, strategy TEXT);
CREATE TABLE IF NOT EXISTS cycles (id INTEGER PRIMARY KEY, started REAL, ended REAL, item TEXT, strategy TEXT,
                                   bought INTEGER, cost REAL, sold INTEGER, proceeds REAL, profit REAL);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS bench (id INTEGER PRIMARY KEY, t REAL, strategy TEXT, minutes REAL, rate REAL, data TEXT);
"""


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()

    def _x(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def event(self, kind: str, **data: Any) -> None:
        self._x("INSERT INTO events (t, kind, data) VALUES (?,?,?)", (time.time(), kind, json.dumps(data, default=str)))

    def sample(self, equity: float, purse: float, realized: float, position: int, mark: float, strategy: str) -> None:
        self._x("INSERT INTO samples (t, equity, purse, realized, position, mark, strategy) VALUES (?,?,?,?,?,?,?)",
                (time.time(), equity, purse, realized, position, mark, strategy))

    def cycle(self, started: float, item: str, strategy: str, bought: int, cost: float, sold: int, proceeds: float,
              profit: float) -> None:
        self._x("INSERT INTO cycles (started, ended, item, strategy, bought, cost, sold, proceeds, profit) "
                "VALUES (?,?,?,?,?,?,?,?,?)", (started, time.time(), item, strategy, bought, cost, sold, proceeds, profit))

    def bench(self, name: str, minutes: float, rate: float, **data: Any) -> None:
        self._x("INSERT INTO bench (t, strategy, minutes, rate, data) VALUES (?,?,?,?,?)",
                (time.time(), name, minutes, rate, json.dumps(data, default=str)))

    def put(self, key: str, value: Any) -> None:
        self._x("INSERT OR REPLACE INTO kv (k, v) VALUES (?,?)", (key, json.dumps(value, default=str)))

    def get(self, key: str, default: Any = None) -> Any:
        rows = self._x("SELECT v FROM kv WHERE k=?", (key,))
        return json.loads(rows[0][0]) if rows else default

    def delete(self, key: str) -> None:
        self._x("DELETE FROM kv WHERE k=?", (key,))

    def prefixed(self, prefix: str) -> list[tuple[str, Any]]:
        """Every (key, value) whose key starts with ``prefix``."""
        rows = self._x("SELECT k, v FROM kv WHERE substr(k, 1, ?) = ? ORDER BY k", (len(prefix), prefix))
        return [(k, json.loads(v)) for k, v in rows]

    def samples_since(self, t0: float) -> list[tuple]:
        return self._x("SELECT t, equity, purse, realized, position, mark, strategy FROM samples WHERE t>=? ORDER BY t", (t0,))

    def last_sample_t(self, before: float) -> float | None:
        """When the bot last read the market before ``before`` (how long ago a stopped bot was last alive)."""
        return self._x("SELECT MAX(t) FROM samples WHERE t < ?", (before,))[0][0]

    def recent_cycles(self, limit: int = 200) -> list[tuple]:
        return self._x("SELECT started, ended, item, strategy, bought, cost, sold, proceeds, profit FROM cycles "
                       "ORDER BY id DESC LIMIT ?", (limit,))

    def recent_events(self, limit: int = 300) -> list[tuple]:
        return self._x("SELECT t, kind, data FROM events ORDER BY id DESC LIMIT ?", (limit,))

    def item_history(self, item: str, since: float) -> tuple[int, float, float]:
        """Completed cycles of ``item`` that ended after ``since``: (count, total profit, total seconds)."""
        n, profit, secs = self._x("SELECT COUNT(*), COALESCE(SUM(profit),0), COALESCE(SUM(ended - started),0) "
                                  "FROM cycles WHERE lower(item)=lower(?) AND ended>=?", (item, since))[0]
        return int(n), float(profit), float(secs)

    def item_histories(self) -> dict[str, tuple[int, float, float]]:
        """Every item with completed cycles -> (count, total profit, total seconds)."""
        return {r[0]: (int(r[1]), float(r[2] or 0), float(r[3] or 0)) for r in self._x(
            "SELECT MAX(item), COUNT(*), SUM(profit), SUM(ended - started) FROM cycles WHERE item IS NOT NULL "
            "GROUP BY lower(item)")}

    def bench_since(self, item: str, since: float) -> list[tuple]:
        """Benchmarks of ``item`` since ``since``, newest first: (t, minutes, rate, data)."""
        return self._x("SELECT t, minutes, rate, data FROM bench WHERE strategy=? AND t>=? ORDER BY t DESC",
                       (item, since))

    def recent_bench(self, limit: int = 50) -> list[tuple]:
        return self._x("SELECT t, strategy, minutes, rate, data FROM bench ORDER BY id DESC LIMIT ?", (limit,))

    def totals(self) -> tuple:
        return self._x("SELECT COUNT(*), COALESCE(SUM(profit),0), COALESCE(SUM(bought),0), COALESCE(SUM(sold),0) FROM cycles")[0]
