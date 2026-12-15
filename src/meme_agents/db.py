"""SQLite storage: one file holds the trade log, positions, fills, equity snapshots and agent events."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import Position, utcnow

SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mode TEXT NOT NULL,
    mint TEXT NOT NULL,
    symbol TEXT,
    pair TEXT,
    source TEXT,
    state TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    candidate_json TEXT,
    rug_json TEXT,
    size_quote REAL,
    reject_reason TEXT,
    close_reason TEXT,
    reason_text TEXT,
    asset_class TEXT NOT NULL DEFAULT 'crypto_meme',
    venue TEXT,
    config_version TEXT,               -- trading-rules version the trade was made under (config_version.py)
    excluded_reason TEXT               -- set by the owner (CLI exclude-trade): left out of every comparison
);
CREATE INDEX IF NOT EXISTS idx_trades_mint ON trades(mint);

CREATE TABLE IF NOT EXISTS positions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER NOT NULL REFERENCES trades(id),
    mode TEXT NOT NULL,
    mint TEXT NOT NULL,
    symbol TEXT,
    pair TEXT,
    qty REAL NOT NULL,
    entry_price REAL NOT NULL,
    cost REAL NOT NULL,
    opened_at TEXT NOT NULL,
    high_water REAL NOT NULL,
    last_price REAL NOT NULL,
    liquidity_usd REAL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open',   -- open | pending_open | pending_close | closed | void
    pending_signature TEXT,
    pending_since TEXT,
    pending_reason TEXT,
    pending_expected REAL,                -- expected SOL out for a pending sell (estimate)
    closed_at TEXT,
    exit_price REAL,
    proceeds REAL,
    pnl REAL,
    close_reason TEXT,
    asset_class TEXT NOT NULL DEFAULT 'crypto_meme'
);

CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL,
    trade_id INTEGER,
    position_id INTEGER,
    side TEXT NOT NULL,
    status TEXT NOT NULL,          -- filled | rejected | failed
    mint TEXT NOT NULL,
    ref_price REAL,
    fill_price REAL,
    qty REAL,
    notional REAL,
    fee REAL,
    slippage_pct REAL,
    signature TEXT,
    error TEXT,
    reason TEXT,
    equity_after REAL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    agent TEXT NOT NULL,
    kind TEXT NOT NULL,
    trade_id INTEGER,
    mint TEXT,
    message TEXT NOT NULL,
    data_json TEXT
);

CREATE TABLE IF NOT EXISTS equity_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL,
    equity REAL NOT NULL,
    cash REAL NOT NULL,
    positions_value REAL NOT NULL
);

-- every price the bot saw for a position, in the position's quote units. Recorded while it is open and for
-- a while after it closes (config watch_after_close_minutes), so replay can test exit rules that hold longer.
CREATE TABLE IF NOT EXISTS price_ticks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    position_id INTEGER NOT NULL,
    ts TEXT NOT NULL,
    price REAL NOT NULL,
    liquidity_usd REAL
);
CREATE INDEX IF NOT EXISTS idx_ticks_position ON price_ticks(position_id, id);

CREATE TABLE IF NOT EXISTS kv (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS process_starts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    mode TEXT NOT NULL
);
"""


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse(ts: str | None) -> datetime | None:
    return datetime.fromisoformat(ts) if ts else None


class Database:
    """Thread-safe thin wrapper; the worker thread and the web app share one connection."""

    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(positions)").fetchall()}
        for col, typ in (("pending_signature", "TEXT"), ("pending_since", "TEXT"), ("pending_reason", "TEXT"),
                         ("pending_expected", "REAL")):
            if col not in cols:
                self._conn.execute(f"ALTER TABLE positions ADD COLUMN {col} {typ}")
        # multi-asset: rows written before adapters existed are all Solana meme coins
        if "asset_class" not in cols:
            self._conn.execute("ALTER TABLE positions ADD COLUMN asset_class TEXT NOT NULL DEFAULT 'crypto_meme'")
        tcols = {r[1] for r in self._conn.execute("PRAGMA table_info(trades)").fetchall()}
        if "asset_class" not in tcols:
            self._conn.execute("ALTER TABLE trades ADD COLUMN asset_class TEXT NOT NULL DEFAULT 'crypto_meme'")
        if "venue" not in tcols:
            self._conn.execute("ALTER TABLE trades ADD COLUMN venue TEXT")
            self._conn.execute("UPDATE trades SET venue='solana' WHERE venue IS NULL")
        if "config_version" not in tcols:  # trades from before versioning keep NULL (= unknown)
            self._conn.execute("ALTER TABLE trades ADD COLUMN config_version TEXT")
        if "excluded_reason" not in tcols:
            self._conn.execute("ALTER TABLE trades ADD COLUMN excluded_reason TEXT")

    # -- low level -------------------------------------------------------
    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def query(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # -- kv --------------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        rows = self.query("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def set(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

    # -- events ----------------------------------------------------------
    def add_event(
        self,
        agent: str,
        kind: str,
        message: str,
        trade_id: int | None = None,
        mint: str | None = None,
        data: dict | None = None,
    ) -> int:
        cur = self.execute(
            "INSERT INTO events(ts,agent,kind,trade_id,mint,message,data_json) VALUES(?,?,?,?,?,?,?)",
            (_iso(utcnow()), agent, kind, trade_id, mint, message, json.dumps(data, default=str) if data else None),
        )
        return int(cur.lastrowid)

    def recent_events(self, limit: int = 100) -> list[dict]:
        return self.query("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))

    # -- trades ----------------------------------------------------------
    def create_trade(self, mode: str, mint: str, symbol: str, pair: str, source: str, candidate: dict,
                     asset_class: str = "crypto_meme", venue: str | None = None,
                     config_version: str | None = None) -> int:
        now = _iso(utcnow())
        cur = self.execute(
            "INSERT INTO trades(mode,mint,symbol,pair,source,state,created_at,updated_at,candidate_json,"
            "asset_class,venue,config_version) VALUES(?,?,?,?,?,'CANDIDATE',?,?,?,?,?,?)",
            (mode, mint, symbol, pair, source, now, now, json.dumps(candidate, default=str), asset_class, venue,
             config_version),
        )
        return int(cur.lastrowid)

    def update_trade(self, trade_id: int, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = _iso(utcnow())
        cols = ", ".join(f"{k}=?" for k in fields)
        self.execute(f"UPDATE trades SET {cols} WHERE id=?", (*fields.values(), trade_id))

    def set_excluded(self, trade_id: int, reason: str | None) -> bool:
        """Mark a trade as left out of comparisons (bad data, e.g. a fake price); reason None = include again."""
        return self.execute("UPDATE trades SET excluded_reason=? WHERE id=?", (reason, trade_id)).rowcount > 0

    def excluded_trades(self) -> dict[int, str]:
        return {r["id"]: r["excluded_reason"] for r in
                self.query("SELECT id, excluded_reason FROM trades WHERE excluded_reason IS NOT NULL")}

    def trade(self, trade_id: int) -> dict | None:
        rows = self.query("SELECT * FROM trades WHERE id=?", (trade_id,))
        return rows[0] if rows else None

    def recent_trades(self, limit: int = 100, mode: str | None = None) -> list[dict]:
        if mode is None:
            return self.query("SELECT * FROM trades ORDER BY id DESC LIMIT ?", (limit,))
        return self.query("SELECT * FROM trades WHERE mode=? ORDER BY id DESC LIMIT ?", (mode, limit))

    def last_seen_mint(self, mint: str, mode: str | None = None) -> datetime | None:
        if mode is not None:  # shadow portfolios keep their own cooldowns
            rows = self.query("SELECT MAX(created_at) AS ts FROM trades WHERE mint=? AND mode=?", (mint, mode))
            return _parse(rows[0]["ts"]) if rows and rows[0]["ts"] else None
        rows = self.query("SELECT MAX(created_at) AS ts FROM trades WHERE mint=? AND mode NOT LIKE 'shadow:%' "
                          "AND mode NOT LIKE 'book:%'",
                          (mint,))
        return _parse(rows[0]["ts"]) if rows and rows[0]["ts"] else None

    def last_stop_loss(self, mint: str, mode: str) -> datetime | None:
        """When a position in this token was last closed on its stop loss (incl. 'sl:balance_zero')."""
        rows = self.query("SELECT MAX(closed_at) AS ts FROM positions WHERE mint=? AND mode=? AND status='closed'"
                          " AND (close_reason='sl' OR close_reason LIKE 'sl:%')", (mint, mode))
        return _parse(rows[0]["ts"]) if rows and rows[0]["ts"] else None

    # -- positions -------------------------------------------------------
    def insert_position(
        self, mode: str, trade_id: int, mint: str, symbol: str, pair: str, qty: float, entry_price: float,
        cost: float, liquidity_usd: float, status: str = "open", pending_signature: str | None = None,
        pending_reason: str | None = None,
    ) -> int:
        cur = self.execute(
            "INSERT INTO positions(trade_id,mode,mint,symbol,pair,qty,entry_price,cost,opened_at,high_water,"
            "last_price,liquidity_usd,status,pending_signature,pending_since,pending_reason,asset_class)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,"
            "COALESCE((SELECT asset_class FROM trades WHERE id=?),'crypto_meme'))",  # inherits the trade's class
            (trade_id, mode, mint, symbol, pair, qty, entry_price, cost, _iso(utcnow()), entry_price, entry_price,
             liquidity_usd, status, pending_signature, _iso(utcnow()) if pending_signature else None,
             pending_reason, trade_id),
        )
        return int(cur.lastrowid)

    def pending_positions(self, mode: str) -> list[dict]:
        return self.query(
            "SELECT * FROM positions WHERE status IN ('pending_open','pending_close') AND mode=? ORDER BY id",
            (mode,))

    def position_row(self, position_id: int) -> dict | None:
        rows = self.query("SELECT * FROM positions WHERE id=?", (position_id,))
        return rows[0] if rows else None

    def set_pending(self, position_id: int, status: str, signature: str | None, reason: str | None,
                    expected: float | None = None) -> None:
        self.execute(
            "UPDATE positions SET status=?, pending_signature=?, pending_since=?, pending_reason=?,"
            " pending_expected=? WHERE id=?",
            (status, signature, _iso(utcnow()) if signature else None, reason, expected, position_id),
        )

    def activate_position(self, position_id: int, qty: float, entry_price: float) -> None:
        self.execute(
            "UPDATE positions SET status='open', qty=?, entry_price=?, high_water=?, last_price=?,"
            " pending_signature=NULL, pending_since=NULL, pending_reason=NULL, pending_expected=NULL WHERE id=?",
            (qty, entry_price, entry_price, entry_price, position_id),
        )

    def void_position(self, position_id: int, reason: str) -> None:
        """A buy that never landed: not a trade, excluded from win/loss stats."""
        self.execute("UPDATE positions SET status='void', closed_at=?, close_reason=? WHERE id=?",
                     (_iso(utcnow()), reason, position_id))

    def open_positions(self, mode: str) -> list[Position]:
        rows = self.query("SELECT * FROM positions WHERE status='open' AND mode=? ORDER BY id", (mode,))
        return [
            Position(
                id=r["id"], trade_id=r["trade_id"], mint=r["mint"], symbol=r["symbol"], pair=r["pair"], qty=r["qty"],
                entry_price=r["entry_price"], cost=r["cost"], opened_at=_parse(r["opened_at"]),
                high_water=r["high_water"], last_price=r["last_price"], liquidity_usd=r["liquidity_usd"] or 0.0,
            )
            for r in rows
        ]

    def mark_position(self, position_id: int, price: float, high_water: float, liquidity_usd: float) -> None:
        self.execute(
            "UPDATE positions SET last_price=?, high_water=?, liquidity_usd=? WHERE id=?",
            (price, high_water, liquidity_usd, position_id),
        )

    def close_position(self, position_id: int, exit_price: float, proceeds: float, pnl: float, reason: str) -> None:
        self.execute(
            "UPDATE positions SET status='closed', closed_at=?, exit_price=?, proceeds=?, pnl=?, close_reason=?,"
            " last_price=? WHERE id=?",
            (_iso(utcnow()), exit_price, proceeds, pnl, reason, exit_price, position_id),
        )

    def closed_positions(self, mode: str, limit: int | None = None) -> list[dict]:
        sql = "SELECT * FROM positions WHERE status='closed' AND mode=? ORDER BY id DESC"
        if limit:
            sql += f" LIMIT {int(limit)}"
        return self.query(sql, (mode,))

    # -- orders ----------------------------------------------------------
    def add_order(self, mode: str, **f: Any) -> int:
        f.setdefault("ts", _iso(utcnow()))
        f["mode"] = mode
        cols = ",".join(f)
        cur = self.execute(f"INSERT INTO orders({cols}) VALUES({','.join('?' * len(f))})", tuple(f.values()))
        return int(cur.lastrowid)

    def recent_orders(self, limit: int = 100) -> list[dict]:
        return self.query("SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,))

    # -- equity ----------------------------------------------------------
    def snapshot_equity(self, mode: str, equity: float, cash: float, positions_value: float) -> None:
        self.execute(
            "INSERT INTO equity_snapshots(ts,mode,equity,cash,positions_value) VALUES(?,?,?,?,?)",
            (_iso(utcnow()), mode, equity, cash, positions_value),
        )

    def equity_series(self, mode: str, limit: int = 2000) -> list[dict]:
        rows = self.query(
            "SELECT ts, equity FROM equity_snapshots WHERE mode=? ORDER BY id DESC LIMIT ?", (mode, limit)
        )
        return list(reversed(rows))

    def equity_series_sampled(self, mode: str, max_points: int = 800) -> list[dict]:
        """Whole history, thinned to about max_points evenly spaced snapshots (always keeps the latest)."""
        return self.query(
            "SELECT ts, equity FROM (SELECT id, ts, equity, ROW_NUMBER() OVER (ORDER BY id) AS rn,"
            " COUNT(*) OVER () AS n FROM equity_snapshots WHERE mode=?)"
            " WHERE (rn - 1) % MAX(1, n / ?) = 0 OR rn = n ORDER BY id",
            (mode, max(1, int(max_points))),
        )

    def daily_last_equity(self, mode: str) -> list[dict]:
        """Last equity snapshot of each Asia/Bangkok day (UTC+7, no DST), oldest first."""
        return self.query(
            "SELECT date(ts, '+7 hours') AS date, equity FROM equity_snapshots WHERE id IN"
            " (SELECT MAX(id) FROM equity_snapshots WHERE mode=? GROUP BY date(ts, '+7 hours')) ORDER BY id",
            (mode,),
        )

    # -- price ticks (replay) ---------------------------------------------
    def add_ticks(self, rows: list[tuple[int, float, float | None]]) -> None:
        """rows: (position_id, price, liquidity_usd), all stamped now."""
        if not rows:
            return
        now = _iso(utcnow())
        with self._lock:
            self._conn.executemany("INSERT INTO price_ticks(position_id,ts,price,liquidity_usd) VALUES(?,?,?,?)",
                                   [(pid, now, price, liq) for pid, price, liq in rows])

    def ticks(self, position_id: int) -> list[dict]:
        return self.query("SELECT ts, price FROM price_ticks WHERE position_id=? ORDER BY id", (position_id,))

    def watched_closed_positions(self, mode: str, since: datetime) -> list[dict]:
        """Closed positions still inside their post-close watch window (opened at/after `since`)."""
        return self.query("SELECT id, mint, symbol FROM positions WHERE mode=? AND status='closed' AND opened_at>=?",
                          (mode, _iso(since)))

    # -- process starts (crash-loop detection) ---------------------------
    def record_start(self, mode: str) -> None:
        self.execute("INSERT INTO process_starts(ts,mode) VALUES(?,?)", (_iso(utcnow()), mode))

    def starts_since(self, since: datetime) -> int:
        rows = self.query("SELECT COUNT(*) AS n FROM process_starts WHERE ts>=?", (_iso(since),))
        return int(rows[0]["n"])
