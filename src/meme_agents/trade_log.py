"""Full trade log (#25): one row per closed position, joining what is spread across trades/positions/orders.

Read-only. `python -m meme_agents trade-log [--mode paper] [--csv PATH]` prints a stop-loss breakdown and can write
the rows to CSV. Where a stop-loss trade's loss comes from:

    pnl_pct ~= exit_ref_vs_entry_pct (stop distance + gap past the stop) - exit slippage - fees
    gap_past_stop_pct = how far below the stop the first price the bot saw after crossing it was
                        (price moved between two price checks, or the feed lagged)
"""

from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from .db import Database

FIELDS = (
    "position_id", "trade_id", "mode", "config_version", "symbol", "mint", "source", "signals",
    "opened_at", "closed_at", "hold_minutes", "size", "liquidity_usd_at_entry", "pool_age_minutes_at_entry",
    "rug_score", "rug_danger_risks", "top10_holders_pct", "lp_locked_pct",
    "entry_ref", "entry_fill", "entry_slippage_pct", "entry_fee",
    "exit_ref", "exit_fill", "exit_slippage_pct", "exit_fee",
    "close_reason", "peak_pct", "exit_ref_vs_entry_pct", "stop_loss_pct", "gap_past_stop_pct",
    "fees_pct", "pnl", "pnl_pct", "excluded_reason",
)


def _loads(raw: str | None) -> dict:
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except (TypeError, ValueError):
        return {}


def _pct(a: float | None, b: float | None) -> float | None:
    return round((a / b - 1) * 100, 3) if a and b else None


def _minutes(a: str | None, b: str | None) -> float | None:
    if not a or not b:
        return None
    try:
        return round((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 60, 1)
    except (TypeError, ValueError):  # unparsable or naive/aware mix: unknown rather than a crash
        return None


def closed_trades(db: Database, mode: str, stop_loss_pct: float | None = None) -> list[dict[str, Any]]:
    """stop_loss_pct: the SL in force (for gap_past_stop_pct). Trades made before a change use today's value;
    when config_version is set, the stored rules of that version are used instead."""
    from .config_version import rules_of

    rows = db.query(
        "SELECT p.*, t.source, t.candidate_json, t.rug_json, t.config_version, t.excluded_reason "
        "FROM positions p JOIN trades t ON t.id = p.trade_id "
        "WHERE p.mode = ? AND p.status = 'closed' ORDER BY p.closed_at", (mode,))
    orders: dict[tuple[int, str], dict] = {}
    for o in db.query("SELECT * FROM orders WHERE mode = ? AND status = 'filled' AND position_id IS NOT NULL "
                      "ORDER BY id", (mode,)):
        orders[(o["position_id"], o["side"])] = o  # last fill per side wins
    versions: dict[str, float | None] = {}
    out = []
    for p in rows:
        cand, rug = _loads(p["candidate_json"]), _loads(p["rug_json"])
        buy, sell = orders.get((p["id"], "buy"), {}), orders.get((p["id"], "sell"), {})
        ver = p["config_version"]
        sl = stop_loss_pct
        if ver:
            if ver not in versions:
                versions[ver] = (rules_of(db, ver) or {}).get("stop_loss_pct")
            sl = versions[ver] if versions[ver] is not None else stop_loss_pct
        entry = p["entry_price"]
        exit_ref = sell.get("ref_price")
        exit_vs_entry = _pct(exit_ref, entry)
        gap = None
        if p["close_reason"] == "sl" and sl and exit_vs_entry is not None:
            gap = round(exit_vs_entry + sl, 3)  # negative = went past the stop
        fees = (buy.get("fee") or 0) + (sell.get("fee") or 0)
        out.append({
            "position_id": p["id"], "trade_id": p["trade_id"], "mode": p["mode"], "config_version": ver,
            "symbol": p["symbol"], "mint": p["mint"], "source": p["source"],
            "signals": "|".join(cand.get("signals") or []),
            "opened_at": p["opened_at"], "closed_at": p["closed_at"],
            "hold_minutes": _minutes(p["opened_at"], p["closed_at"]),
            "size": p["cost"], "liquidity_usd_at_entry": cand.get("liquidity_usd"),
            "pool_age_minutes_at_entry": _minutes(cand.get("pool_created_at"), p["opened_at"]),
            "rug_score": rug.get("score_normalised"), "rug_danger_risks": "|".join(rug.get("danger_risks") or []),
            "top10_holders_pct": rug.get("top10_holders_pct"), "lp_locked_pct": rug.get("lp_locked_pct"),
            "entry_ref": buy.get("ref_price"), "entry_fill": entry, "entry_slippage_pct": buy.get("slippage_pct"),
            "entry_fee": buy.get("fee"),
            "exit_ref": exit_ref, "exit_fill": p["exit_price"], "exit_slippage_pct": sell.get("slippage_pct"),
            "exit_fee": sell.get("fee"),
            "close_reason": p["close_reason"], "peak_pct": _pct(p["high_water"], entry),
            "exit_ref_vs_entry_pct": exit_vs_entry, "stop_loss_pct": sl, "gap_past_stop_pct": gap,
            "fees_pct": round(fees / p["cost"] * 100, 3) if p["cost"] else None,
            "pnl": p["pnl"], "pnl_pct": round(p["pnl"] / p["cost"] * 100, 3) if p["cost"] else None,
            "excluded_reason": p["excluded_reason"],
        })
    return out


def _avg(xs: list[float]) -> float | None:
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 2) if xs else None


def stop_loss_breakdown(rows: list[dict]) -> dict[str, Any]:
    sl = [r for r in rows if r["close_reason"] == "sl"]
    return {
        "trades": len(sl),
        "pnl_total": round(sum(r["pnl"] or 0 for r in sl), 2),
        "avg_pnl_pct": _avg([r["pnl_pct"] for r in sl]),
        "avg_stop_loss_pct": _avg([r["stop_loss_pct"] for r in sl]),
        "avg_gap_past_stop_pct": _avg([r["gap_past_stop_pct"] for r in sl]),
        "worst_gap_past_stop_pct": min((r["gap_past_stop_pct"] for r in sl if r["gap_past_stop_pct"] is not None),
                                       default=None),
        "avg_exit_slippage_pct": _avg([r["exit_slippage_pct"] for r in sl]),
        "avg_entry_slippage_pct": _avg([r["entry_slippage_pct"] for r in sl]),
        "avg_fees_pct": _avg([r["fees_pct"] for r in sl]),
        "avg_hold_minutes": _avg([r["hold_minutes"] for r in sl]),
    }


def by_reason(rows: list[dict]) -> list[dict[str, Any]]:
    groups: dict[str, list[dict]] = {}
    for r in rows:
        groups.setdefault(r["close_reason"] or "?", []).append(r)
    return [{"reason": k, "trades": len(v), "wins": sum(1 for r in v if (r["pnl"] or 0) > 0),
             "pnl": round(sum(r["pnl"] or 0 for r in v), 2), "avg_pnl_pct": _avg([r["pnl_pct"] for r in v])}
            for k, v in sorted(groups.items(), key=lambda kv: sum(r["pnl"] or 0 for r in kv[1]))]


def write_csv(rows: list[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)


def format_report(rows: list[dict]) -> str:
    lines = [f"closed trades: {len(rows)}, pnl {round(sum(r['pnl'] or 0 for r in rows), 2)}", "", "by exit reason:"]
    for g in by_reason(rows):
        lines.append(f"  {g['reason']:<14} {g['trades']:>4} trades  {g['wins']:>3} wins  pnl {g['pnl']:>9}  "
                     f"avg {g['avg_pnl_pct']}%")
    lines += ["", "stop-loss breakdown:"]
    lines += [f"  {k}: {v}" for k, v in stop_loss_breakdown(rows).items()]
    vers = sorted({r["config_version"] or "(before versioning)" for r in rows})
    lines += ["", f"config versions: {', '.join(vers)}"]
    return "\n".join(lines)
