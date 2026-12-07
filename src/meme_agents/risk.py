"""Exit rules (SL / TP / trailing stop / timeout) and the daily-loss kill switch."""

from __future__ import annotations

from datetime import datetime
from typing import Callable

from .config import TZ, RiskConfig
from .db import Database
from .models import CloseReason, Position, utcnow


def evaluate_exit(pos: Position, cfg: RiskConfig, now: datetime | None = None) -> CloseReason | None:
    price, entry = pos.last_price, pos.entry_price
    if entry <= 0 or price <= 0:
        return None
    if cfg.stop_loss_pct and price <= entry * (1 - cfg.stop_loss_pct / 100):
        return CloseReason.SL
    stop = trailing_stop_price(entry, pos.high_water, cfg)
    if stop is not None and price <= stop:
        return CloseReason.TRAILING_STOP
    if cfg.take_profit_pct and price >= entry * (1 + cfg.take_profit_pct / 100):
        return CloseReason.TP
    if cfg.max_hold_minutes:
        held = ((now or utcnow()) - pos.opened_at).total_seconds() / 60
        if held >= cfg.max_hold_minutes:
            return CloseReason.TIMEOUT
    return None


def trailing_stop_price(entry: float, high_water: float, cfg: RiskConfig) -> float | None:
    """The trailing stop level, or None while it is disabled or not yet armed.

    stop = max(high_water * (1 - trailing_stop_pct), entry * (1 + trailing_floor_pct)): the floor keeps an
    armed trade from closing at roughly break-even, which fees and slippage turn into a small loss.
    """
    if not cfg.trailing_stop_pct or entry <= 0:
        return None
    if high_water < entry * (1 + cfg.trailing_activate_pct / 100):
        return None
    stop = high_water * (1 - cfg.trailing_stop_pct / 100)
    if cfg.trailing_floor_pct:
        stop = max(stop, entry * (1 + cfg.trailing_floor_pct / 100))
    return stop


def bangkok_date(now: datetime | None = None) -> str:
    return (now or utcnow()).astimezone(TZ).date().isoformat()


class KillSwitch:
    """Trips when today's equity (Asia/Bangkok day) falls by pct from the day's opening equity.

    Once tripped it stays tripped - also across process restarts and Docker auto-restarts - until the
    owner runs `python -m meme_agents reset-kill-switch` on the VPS. Auto-restart must not re-arm trading.
    """

    def __init__(self, db: Database, mode: str, pct: float | None, total_pct: float | None = None,
                 starting_equity: Callable[[], float] | None = None):
        self.db = db
        self.mode = mode
        self.pct = pct
        self.total_pct = total_pct  # cumulative stop vs starting equity
        self.starting_equity = starting_equity

    @property
    def key(self) -> str:
        return f"kill_switch:{self.mode}"

    @property
    def state(self) -> dict | None:
        return self.db.get(self.key)

    @property
    def active(self) -> bool:
        return self.state is not None

    def day_start_equity(self, equity: float, now: datetime | None = None) -> float:
        k = f"day_start_equity:{self.mode}:{bangkok_date(now)}"
        v = self.db.get(k)
        if v is None:
            self.db.set(k, equity)
            return equity
        return float(v)

    def pnl_day(self, equity: float, now: datetime | None = None) -> float:
        return equity - self.day_start_equity(equity, now)

    def update(self, equity: float, now: datetime | None = None) -> bool:
        """Returns True only at the moment the switch trips."""
        start = self.day_start_equity(equity, now)
        if self.active:
            return False
        if self.total_pct and self.starting_equity:
            base = self.starting_equity()
            if base > 0 and (base - equity) / base * 100 >= self.total_pct:
                self.db.set(self.key, {
                    "type": "total", "tripped_at": (now or utcnow()).isoformat(), "date": bangkok_date(now),
                    "starting_equity": base, "day_start_equity": start, "equity": equity,
                    "drop_pct": round((base - equity) / base * 100, 2),
                })
                return True
        if not self.pct or start <= 0:
            return False
        drop_pct = (start - equity) / start * 100
        if drop_pct >= self.pct:
            self.db.set(self.key, {
                "type": "daily",
                "tripped_at": (now or utcnow()).isoformat(),
                "date": bangkok_date(now),
                "day_start_equity": start,
                "equity": equity,
                "drop_pct": round(drop_pct, 2),
            })
            return True
        return False

    def reset(self, current_equity: float | None = None, now: datetime | None = None) -> None:
        """Owner action. Re-bases today's opening equity so the switch does not re-trip instantly."""
        self.db.execute("DELETE FROM kv WHERE key=?", (self.key,))
        if current_equity is not None:
            self.db.set(f"day_start_equity:{self.mode}:{bangkok_date(now)}", current_equity)
