"""SQLite log and state store."""
from __future__ import annotations

import json
import sqlite3
import threading

from copy_model import CoinCopy, CopyEvent
from state import AccountSnapshot

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS leaders_seen (leader TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS copy_state (
  leader TEXT NOT NULL, coin TEXT NOT NULL, leader_prev REAL NOT NULL, target REAL NOT NULL,
  locked INTEGER NOT NULL, PRIMARY KEY (leader, coin));
CREATE TABLE IF NOT EXISTS leader_fills (
  leader TEXT NOT NULL, time_ms INTEGER, coin TEXT, side TEXT, px REAL, sz REAL, dir TEXT,
  hash TEXT, tid INTEGER, raw TEXT, UNIQUE (leader, hash, tid));
CREATE TABLE IF NOT EXISTS leader_positions (
  leader TEXT NOT NULL, time_ms INTEGER NOT NULL, equity REAL, coin TEXT, szi REAL, entry_px REAL, upnl REAL);
CREATE TABLE IF NOT EXISTS copy_events (
  leader TEXT NOT NULL, time_ms INTEGER NOT NULL, coin TEXT, kind TEXT, leader_prev REAL, leader_now REAL,
  target_before REAL, target_after REAL, px REAL);
CREATE TABLE IF NOT EXISTS orders (
  time_ms INTEGER NOT NULL, mode TEXT, coin TEXT, size REAL, px REAL, fee REAL, reduce_only INTEGER,
  status TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS skips (time_ms INTEGER NOT NULL, coin TEXT, reason TEXT, delta REAL);
CREATE TABLE IF NOT EXISTS risk_events (time_ms INTEGER NOT NULL, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS equity (time_ms INTEGER NOT NULL, who TEXT NOT NULL, equity REAL NOT NULL);
CREATE INDEX IF NOT EXISTS equity_who_time ON equity (who, time_ms);
"""


class Store:
    def __init__(self, path: str) -> None:
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(_SCHEMA)
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(copy_events)")}
            if "px" not in cols:  # databases made before the column existed
                self._db.execute("ALTER TABLE copy_events ADD COLUMN px REAL")
            self._db.commit()

    def _exec(self, sql: str, args: tuple = ()) -> None:
        with self._lock:
            self._db.execute(sql, args)
            self._db.commit()

    def _query(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def count(self, table: str) -> int:
        return self._query(f"SELECT COUNT(*) FROM {table}")[0][0]

    # --- copy state -------------------------------------------------------
    def load_copy_state(self, leader: str) -> dict[str, CoinCopy] | None:
        if not self._query("SELECT 1 FROM leaders_seen WHERE leader = ?", (leader,)):
            return None
        rows = self._query("SELECT coin, leader_prev, target, locked FROM copy_state WHERE leader = ?", (leader,))
        return {r["coin"]: CoinCopy(r["leader_prev"], r["target"], bool(r["locked"])) for r in rows}

    def save_copy_state(self, leader: str, state: dict[str, CoinCopy]) -> None:
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO leaders_seen (leader) VALUES (?)", (leader,))
            self._db.execute("DELETE FROM copy_state WHERE leader = ?", (leader,))
            self._db.executemany(
                "INSERT INTO copy_state VALUES (?, ?, ?, ?, ?)",
                [(leader, c, v.leader_prev, v.target, int(v.locked)) for c, v in state.items()],
            )
            self._db.commit()

    def claim_mode(self, mode: str) -> None:
        """Bind this database to one mode. Paper/tracker targets must never be replayed into a live account."""
        cur = self.meta_get("mode")
        if cur is None:
            self.meta_set("mode", mode)
        elif cur != mode:
            raise ValueError(f"database was written in {cur} mode; use a fresh db_path for {mode} mode "
                             "(the bot re-baselines and copies only new moves from there)")

    # --- meta -------------------------------------------------------------
    def meta_get(self, key: str) -> str | None:
        rows = self._query("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0][0] if rows else None

    def meta_set(self, key: str, value: str) -> None:
        self._exec("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                   (key, value))

    # --- logs -------------------------------------------------------------
    def record_leader_fill(self, leader: str, fill: dict) -> None:
        self._exec(
            "INSERT OR IGNORE INTO leader_fills VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (leader, int(fill.get("time", 0)), fill.get("coin"), fill.get("side"), float(fill.get("px", 0)),
             float(fill.get("sz", 0)), fill.get("dir"), fill.get("hash"), fill.get("tid"), json.dumps(fill)),
        )

    def record_leader_snapshot(self, leader: str, snap: AccountSnapshot) -> None:
        rows = [(leader, snap.time_ms, snap.equity, p.coin, p.szi, p.entry_px, p.unrealized_pnl)
                for p in snap.positions.values()] or [(leader, snap.time_ms, snap.equity, None, 0, None, None)]
        with self._lock:
            self._db.executemany("INSERT INTO leader_positions VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
            self._db.commit()

    def record_event(self, leader: str, ev: CopyEvent, time_ms: int, px: float | None = None) -> None:
        """px: the coin's mid when the event was seen."""
        self._exec("INSERT INTO copy_events (leader, time_ms, coin, kind, leader_prev, leader_now, target_before, "
                   "target_after, px) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (leader, time_ms, ev.coin, ev.kind, ev.leader_prev, ev.leader_now, ev.target_before,
                    ev.target_after, px))

    def record_order(self, time_ms: int, mode: str, coin: str, size: float, px: float | None, fee: float,
                     reduce_only: bool, status: str, error: str | None) -> None:
        self._exec("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (time_ms, mode, coin, size, px, fee, int(reduce_only), status, error))

    def record_skip(self, time_ms: int, coin: str, reason: str, delta: float) -> None:
        self._exec("INSERT INTO skips VALUES (?, ?, ?, ?)", (time_ms, coin, reason, delta))

    def record_risk_event(self, time_ms: int, kind: str, detail: str) -> None:
        self._exec("INSERT INTO risk_events VALUES (?, ?, ?)", (time_ms, kind, detail))

    def record_equity(self, time_ms: int, who: str, equity: float) -> None:
        self._exec("INSERT INTO equity VALUES (?, ?, ?)", (time_ms, who, equity))

    # --- report queries ---------------------------------------------------
    def equity_series(self, who: str, start_ms: int, end_ms: int, with_prior: bool = False) -> list[tuple[int, float]]:
        """with_prior: also the last point before start_ms, so a day's change starts at its true opening value."""
        rows = self._query("SELECT time_ms, equity FROM equity WHERE who = ? AND time_ms BETWEEN ? AND ? "
                           "ORDER BY time_ms", (who, start_ms, end_ms))
        out = [(r[0], r[1]) for r in rows]
        if with_prior:
            prior = self._query("SELECT time_ms, equity FROM equity WHERE who = ? AND time_ms < ? "
                                "ORDER BY time_ms DESC LIMIT 1", (who, start_ms))
            out = [(r[0], r[1]) for r in prior] + out
        return out

    def ended_before(self, leader: str, coin: str, before_ms: int) -> bool:
        """Did the leader close or flip `coin` before this time?"""
        return bool(self._query("SELECT 1 FROM copy_events WHERE leader = ? AND coin = ? AND kind IN ('close', 'flip') "
                                "AND time_ms < ? LIMIT 1", (leader, coin, before_ms)))

    def orders_between(self, start_ms: int, end_ms: int) -> list[dict]:
        rows = self._query("SELECT * FROM orders WHERE time_ms BETWEEN ? AND ? ORDER BY time_ms", (start_ms, end_ms))
        return [{**dict(r), "reduce_only": bool(r["reduce_only"])} for r in rows]

    def skips_between(self, start_ms: int, end_ms: int) -> list[dict]:
        rows = self._query("SELECT * FROM skips WHERE time_ms BETWEEN ? AND ? ORDER BY time_ms", (start_ms, end_ms))
        return [dict(r) for r in rows]
