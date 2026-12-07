"""Read-only view model for the dashboard page: stats, daily PnL, enriched positions and trade history.

Nothing here places orders or touches the wallet; it only reads the SQLite log and the executor's marks.
No value from Settings/.env is returned (the FX rate comes from config.yaml, which holds no secrets).
"""

from __future__ import annotations

import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from .config import TZ
from .http import redact
from .models import utcnow

if TYPE_CHECKING:  # pragma: no cover
    from .runtime import Runtime


def _pct(part: float | None, base: float | None) -> float | None:
    if part is None or not base:
        return None
    return round(part / base * 100, 4)


def _bkk_date(iso: str | None) -> str | None:
    if not iso:
        return None
    return datetime.fromisoformat(iso).astimezone(TZ).date().isoformat()


def _minutes_between(start: str | None, end: str | None = None) -> float | None:
    if not start:
        return None
    t0 = datetime.fromisoformat(start)
    t1 = datetime.fromisoformat(end) if end else utcnow()
    return round((t1 - t0).total_seconds() / 60, 1)


def trade_stats(closed: list[dict]) -> dict[str, Any]:
    """Per-trade statistics over closed positions (realized PnL, quote currency)."""
    pnls = [float(p["pnl"] or 0.0) for p in closed]
    wins = [x for x in pnls if x > 0]
    losses = [x for x in pnls if x <= 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    best = max(closed, key=lambda p: p["pnl"] or 0.0, default=None)
    worst = min(closed, key=lambda p: p["pnl"] or 0.0, default=None)
    holds = [m for m in (_minutes_between(p["opened_at"], p["closed_at"]) for p in closed) if m is not None]

    def brief(p: dict | None) -> dict | None:
        if p is None:
            return None
        return {"symbol": p["symbol"], "pnl": p["pnl"], "pnl_pct": _pct(p["pnl"], p["cost"]),
                "closed_at": p["closed_at"]}

    return {
        "trades": len(pnls),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(pnls) * 100, 2) if pnls else None,
        "realized_pnl": round(sum(pnls), 6),
        "avg_pnl": round(sum(pnls) / len(pnls), 6) if pnls else None,
        "avg_win": round(gross_win / len(wins), 6) if wins else None,
        "avg_loss": round(-gross_loss / len(losses), 6) if losses else None,
        "profit_factor": round(gross_win / gross_loss, 3) if gross_loss > 0 else None,
        "avg_hold_minutes": round(sum(holds) / len(holds), 1) if holds else None,
        "best": brief(best if best and (best["pnl"] or 0) > 0 else None),
        "worst": brief(worst if worst and (worst["pnl"] or 0) < 0 else None),
    }


def daily_pnl(closed: list[dict], daily_equity: list[dict], starting_equity: float) -> list[dict]:
    """One row per Asia/Bangkok day: realized PnL of trades closed that day, and the equity change that day.

    equity_change uses the last snapshot of each day vs the previous day's last snapshot (the first day is
    measured from the starting equity), so it also counts unrealized moves and fees.
    """
    days: dict[str, dict] = {}
    for p in closed:
        d = _bkk_date(p["closed_at"])
        if d is None:
            continue
        row = days.setdefault(d, {"date": d, "realized": 0.0, "trades": 0, "equity_change": None})
        row["realized"] += float(p["pnl"] or 0.0)
        row["trades"] += 1
    prev = starting_equity
    for snap in daily_equity:  # [{date, equity}] oldest first, one per Bangkok day (Database.daily_last_equity)
        d, eq = snap["date"], float(snap["equity"])
        row = days.setdefault(d, {"date": d, "realized": 0.0, "trades": 0, "equity_change": None})
        row["equity_change"] = round(eq - prev, 6)
        prev = eq
    out = sorted(days.values(), key=lambda r: r["date"])
    for r in out:
        r["realized"] = round(r["realized"], 6)
    return out


def _exit_levels(p: dict, cfg) -> dict[str, float | None]:
    entry, hw = p["entry_price"], p["high_water"]
    trail_armed = bool(cfg.trailing_stop_pct) and hw >= entry * (1 + cfg.trailing_activate_pct / 100)
    return {
        "sl_price": entry * (1 - cfg.stop_loss_pct / 100) if cfg.stop_loss_pct else None,
        "tp_price": entry * (1 + cfg.take_profit_pct / 100) if cfg.take_profit_pct else None,
        "trail_arm_price": entry * (1 + cfg.trailing_activate_pct / 100) if cfg.trailing_stop_pct else None,
        "trail_stop_price": hw * (1 - cfg.trailing_stop_pct / 100) if trail_armed else None,
        "timeout_minutes": cfg.max_hold_minutes,
    }


def _reasons_by_trade(db, trade_ids: list[int]) -> dict[int, dict[str, str | None]]:
    """Entry reason (trade.reason_text at open) and exit reason (the 'close' event text), per trade id."""
    if not trade_ids:
        return {}
    marks = ",".join("?" * len(trade_ids))
    out: dict[int, dict[str, str | None]] = {i: {"entry_reason": None, "exit_reason": None} for i in trade_ids}
    for r in db.query(f"SELECT id, reason_text FROM trades WHERE id IN ({marks})", tuple(trade_ids)):
        out[r["id"]]["entry_reason"] = r["reason_text"]
    for r in db.query(f"SELECT trade_id, message FROM events WHERE kind='close' AND trade_id IN ({marks})"
                      " ORDER BY id", tuple(trade_ids)):
        out[r["trade_id"]]["exit_reason"] = r["message"]
    return out


def positions_view(rt: "Runtime") -> list[dict]:
    rows = []
    positions = rt.executor.get_positions()
    reasons = _reasons_by_trade(rt.db, [p.trade_id for p in positions])
    for p in positions:
        d = {**p.__dict__, "opened_at": p.opened_at.isoformat()}
        mv = p.market_value
        d.update({
            "market_value": mv,
            "unrealized_pnl": mv - p.cost,
            "unrealized_pnl_pct": _pct(mv - p.cost, p.cost),
            "held_minutes": _minutes_between(d["opened_at"]),
            **_exit_levels(d, rt.cfg),
            **reasons.get(p.trade_id, {}),
        })
        rows.append(d)
    return rows


def closed_view(rt: "Runtime", closed: list[dict]) -> list[dict]:
    reasons = _reasons_by_trade(rt.db, [p["trade_id"] for p in closed])
    return [{
        **p,
        "pnl_pct": _pct(p["pnl"], p["cost"]),
        "held_minutes": _minutes_between(p["opened_at"], p["closed_at"]),
        **reasons.get(p["trade_id"], {}),
    } for p in closed]


def _safe_error(err: Any) -> dict | None:
    """TradeLogger redacts before storing; redact again in case the row predates that."""
    if not err:
        return None
    if not isinstance(err, dict):
        err = {"message": str(err)}
    return {"agent": err.get("agent"), "code": err.get("code"), "message": redact(str(err.get("message") or ""))}


def system_view(rt: "Runtime") -> dict[str, Any]:
    thread = rt.thread
    if thread is None:
        worker = "not_started"
    elif not thread.is_alive():
        worker = "dead"
    else:
        worker = "running"
    age = round(time.monotonic() - rt.heartbeat, 1) if rt.heartbeat is not None else None
    stalled_after = max(300.0, 3 * rt.cfg.scan_interval_s)
    if worker == "running" and age is not None and age > stalled_after:
        worker = "stalled"
    last_error = rt.db.get("last_error")
    last_error_ts = None
    rows = rt.db.query("SELECT ts FROM events WHERE kind IN ('error','failed') ORDER BY id DESC LIMIT 1")
    if rows:
        last_error_ts = rows[0]["ts"]
    last_event = rt.db.query("SELECT ts FROM events ORDER BY id DESC LIMIT 1")
    last_snap = rt.db.query("SELECT ts FROM equity_snapshots WHERE mode=? ORDER BY id DESC LIMIT 1", (rt.mode,))
    return {
        "worker": worker,
        "heartbeat_age_s": age,
        "stalled_after_s": stalled_after,
        "exit_only": rt.orchestrator.exit_only,
        "kill_switch": rt.kill_switch.active,
        "scan_interval_s": rt.cfg.scan_interval_s,
        "mark_interval_s": rt.cfg.mark_interval_s,
        "last_event_at": last_event[0]["ts"] if last_event else None,
        "last_equity_snapshot_at": last_snap[0]["ts"] if last_snap else None,
        "last_error": _safe_error(last_error),
        "last_error_at": last_error_ts,
        "server_time": utcnow().isoformat(),
    }


def overview(rt: "Runtime", summary: dict, eq) -> dict[str, Any]:
    start = summary["starting_equity"]
    thb = rt.cfg.live.thb_per_usd if eq.currency.upper() == "USD" else None
    return {
        "cash": eq.cash,
        "positions_value": eq.positions_value,
        "pnl_total_pct": _pct(summary["pnl_total"], start),
        "pnl_day_pct": _pct(summary["pnl_day"], eq.equity - summary["pnl_day"]),
        "thb_per_quote": thb,  # only when the quote currency is USD; config.yaml manual rate, display only
    }
