"""reports/daily-summary.json: the ONLY thing team bots read (from GitHub, read-only). Numbers only, no secrets.

max_drawdown = max over time of (running peak equity - equity) / running peak equity * 100, from the equity
snapshots of the current mode. Reported as a positive percentage.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import TIMEZONE, TZ
from .db import Database
from .executors.base import EquityView
from .models import utcnow
from .risk import KillSwitch, bangkok_date

ALLOWED_KEYS = {
    "date", "timezone", "mode", "currency", "equity", "starting_equity", "pnl_day", "pnl_total", "trades", "wins",
    "losses", "win_rate", "max_drawdown", "open_positions", "running_status", "last_error", "kill_switch",
    "generated_at",
}


def max_drawdown_pct(equities: list[float]) -> float:
    peak, mdd = 0.0, 0.0
    for e in equities:
        peak = max(peak, e)
        if peak > 0:
            mdd = max(mdd, (peak - e) / peak * 100)
    return mdd


def trade_stats(db: Database, mode: str) -> dict[str, Any]:
    closed = db.closed_positions(mode)
    wins = sum(1 for p in closed if (p["pnl"] or 0) > 0)
    losses = len(closed) - wins
    return {
        "trades": len(closed),
        "wins": wins,
        "losses": losses,
        "win_rate": round(wins / len(closed) * 100, 2) if closed else None,
    }


def build_summary(db: Database, mode: str, eq: EquityView, kill_switch: KillSwitch, starting_equity: float,
                  now: datetime | None = None) -> dict[str, Any]:
    stats = trade_stats(db, mode)
    status = db.get("running_status", "running")
    if kill_switch.active:
        status = "kill_switch"
    last_error = db.get("last_error")
    # publish only a short category, never the raw message (it could carry provider URLs or details)
    err_code = None
    if isinstance(last_error, dict):
        err_code = f"{last_error.get('agent', '?')}:{last_error.get('code') or 'other'}"
    elif last_error:
        err_code = "other"
    series = [r["equity"] for r in db.equity_series(mode, limit=100_000)]
    return {
        "date": bangkok_date(now),
        "timezone": TIMEZONE,
        "mode": mode,
        "currency": eq.currency,
        "equity": round(eq.equity, 6),
        "starting_equity": round(starting_equity, 6),
        "pnl_day": round(kill_switch.pnl_day(eq.equity, now), 6),
        "pnl_total": round(eq.equity - starting_equity, 6),
        "trades": stats["trades"],
        "wins": stats["wins"],
        "losses": stats["losses"],
        "win_rate": stats["win_rate"],
        "max_drawdown": round(max_drawdown_pct(series), 4),
        "open_positions": len(db.open_positions(mode)),
        "running_status": status,
        "last_error": err_code,
        "kill_switch": kill_switch.state,
        "generated_at": (now or utcnow()).astimezone(TZ).isoformat(timespec="seconds"),
    }


def write_summary(summary: dict[str, Any], reports_dir: Path) -> Path:
    extra = set(summary) - ALLOWED_KEYS
    if extra:  # guard: nothing unexpected (e.g. config/env values) can leak into the public file
        raise ValueError(f"unexpected keys in daily summary: {sorted(extra)}")
    reports_dir.mkdir(parents=True, exist_ok=True)
    text = json.dumps(summary, indent=2, ensure_ascii=False) + "\n"
    path = reports_dir / "daily-summary.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)
    hist = reports_dir / "history"
    hist.mkdir(exist_ok=True)
    (hist / f"{summary['date']}.json").write_text(text, encoding="utf-8")
    return path
