"""Read-only view model for the dashboard page: stats, daily PnL, enriched positions and trade history.

Nothing here places orders or touches the wallet; it only reads the SQLite log and the executor's marks.
No value from Settings/.env is returned (the FX rate comes from config.yaml, which holds no secrets).
"""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from .config import TZ
from .http import redact
from .models import utcnow
from .risk import trailing_stop_price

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
    return {
        "sl_price": entry * (1 - cfg.stop_loss_pct / 100) if cfg.stop_loss_pct else None,
        "tp_price": entry * (1 + cfg.take_profit_pct / 100) if cfg.take_profit_pct else None,
        "trail_arm_price": entry * (1 + cfg.trailing_activate_pct / 100) if cfg.trailing_stop_pct else None,
        "trail_stop_price": trailing_stop_price(entry, hw, cfg),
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


WINDOWS_HOURS = (24, 72)  # dashboard "last 1 day vs last 3 days" comparison, rolling from now


def recent_windows(portfolios: list[tuple[str, str]], db, now: datetime | None = None) -> list[dict]:
    """Per portfolio, trade stats of positions closed in the last 24h and the last 72h (rolling).

    portfolios: [(label, mode)]. Trades excluded with `exclude-trade` are left out, as in performance.json.
    """
    now = now or utcnow()
    excluded = db.excluded_trades()
    out = []
    for label, mode in portfolios:
        closed = [p for p in db.closed_positions(mode) if p["trade_id"] not in excluded and p["closed_at"]]
        row: dict[str, Any] = {"name": label, "mode": mode}
        for h in WINDOWS_HOURS:
            since = now - timedelta(hours=h)
            st = trade_stats([p for p in closed if datetime.fromisoformat(p["closed_at"]) >= since])
            row[f"h{h}"] = {k: st[k] for k in ("trades", "wins", "win_rate", "realized_pnl", "avg_pnl", "profit_factor")}
        out.append(row)
    return out


# rule keys shown on the dashboard (no secrets: all from config.yaml). Shadows/books are shown as differences.
_RULE_SKIP = {"shadows", "books", "live", "rate_limits", "alerts", "mode", "market", "quote_currency",
              "scan_interval_s", "mark_interval_s", "watch_after_close_minutes", "exit_critical_failures"}
_RULE_SKIP_SCANNER = {"sources", "chain", "max_candidates_per_scan", "dexscreener_queries"}


def _flat(d: dict, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in d.items():
        if isinstance(v, dict):
            out.update(_flat(v, f"{prefix}{k}."))
        else:
            out[prefix + k] = v
    return out


def rule_values(cfg) -> dict[str, Any]:
    """The trading rules of one portfolio as flat `section.key` -> value (entry filters, risk checks, exits, sizing)."""
    d = cfg.model_dump(exclude=_RULE_SKIP)
    d["scanner"] = {k: v for k, v in d["scanner"].items() if k not in _RULE_SKIP_SCANNER}
    ec = d.get("entry_confirm") or {"delay_minutes": None}
    d["entry_confirm"] = {k: v for k, v in ec.items() if k != "max_wait_extra_minutes"}
    return _flat(d)


def rules_view(main_cfg, others: list[tuple[str, Any]]) -> dict[str, Any]:
    """Main portfolio rules in full, and for each shadow only the keys that differ from main."""
    main = rule_values(main_cfg)
    diffs = []
    for name, cfg in others:
        mine = rule_values(cfg)
        changed = {k: {"main": main.get(k), "this": v} for k, v in mine.items() if main.get(k) != v}
        diffs.append({"name": name, "changes": changed})
    return {"main": main, "shadows": diffs}
