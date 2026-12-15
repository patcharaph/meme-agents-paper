"""Performance comparison report (#25 part 2): where the money is won and lost, by group.

reports/performance.json is written with the daily summary and published to the `reports` branch with it. It holds
aggregates only (counts, percentages, USD), never mints, prices of single trades or anything from .env.

For each period (yesterday and the last 7 days, Asia/Bangkok, and all time) and for every portfolio (main, shadows,
books) it gives overall stats, and for the main portfolio it splits them by exit reason, entry signal, volume
spike, pool age, liquidity, Rug Check score, hour of entry and config version.

Stats per group:
    win_rate, avg_win_pct, avg_loss_pct, expectancy_usd (= pnl / trades), expectancy_pct, profit_factor
    (gross win / gross loss), max_drawdown_usd (deepest fall of the group's cumulative PnL, in trade order).
Groups with fewer than MIN_TRADES_TO_JUDGE trades are flagged `small_sample`: read them as hints, not results.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .config import TIMEZONE, TZ
from .db import Database
from .models import utcnow
from .trade_log import closed_trades

MIN_TRADES_TO_JUDGE = 30
_SPIKE_RX = re.compile(r"volume_spike x([0-9.]+)")


def _bucket(value: float | None, edges: list[tuple[float, str]], last: str) -> str:
    if value is None:
        return "unknown"
    for edge, label in edges:
        if value < edge:
            return label
    return last


def pool_age_bucket(r: dict) -> str:
    return _bucket(r.get("pool_age_minutes_at_entry"),
                   [(60, "<1h"), (360, "1-6h"), (1440, "6-24h"), (10080, "1-7d")], ">7d")


def liquidity_bucket(r: dict) -> str:
    return _bucket(r.get("liquidity_usd_at_entry"),
                   [(25_000, "<25k"), (50_000, "25-50k"), (100_000, "50-100k"), (250_000, "100-250k")], ">250k")


def rug_bucket(r: dict) -> str:
    return _bucket(r.get("rug_score"), [(1, "0"), (10, "1-9"), (30, "10-29"), (60, "30-59")], ">=60")


def spike_bucket(r: dict) -> str:
    m = _SPIKE_RX.search(r.get("signals") or "")
    if not m:
        return "no spike"
    return _bucket(float(m.group(1)), [(3, "x<3"), (5, "x3-5"), (10, "x5-10")], "x>=10")


def signal_kind(r: dict) -> str:
    kinds = sorted({_SPIKE_RX.sub("volume_spike", s) for s in (r.get("signals") or "").split("|") if s})
    return "+".join(kinds) or "none"


def hour_bucket(r: dict) -> str:
    if not r.get("opened_at"):
        return "unknown"
    h = datetime.fromisoformat(r["opened_at"]).astimezone(TZ).hour
    return f"{h // 6 * 6:02d}-{h // 6 * 6 + 6:02d}h"


GROUPS: dict[str, Callable[[dict], str]] = {
    "exit_reason": lambda r: r.get("close_reason") or "unknown",
    "signal": signal_kind,
    "volume_spike": spike_bucket,
    "pool_age": pool_age_bucket,
    "liquidity_usd": liquidity_bucket,
    "rug_score": rug_bucket,
    "entry_hour_bkk": hour_bucket,
    "config_version": lambda r: r.get("config_version") or "before_versioning",
}


def stats(rows: list[dict]) -> dict[str, Any]:
    n = len(rows)
    if not n:
        return {"trades": 0}
    pnls = [r["pnl"] or 0.0 for r in rows]
    pcts = [r["pnl_pct"] or 0.0 for r in rows]
    win_pcts = [p for p, usd in zip(pcts, pnls) if usd > 0]
    loss_pcts = [p for p, usd in zip(pcts, pnls) if usd <= 0]
    gross_win = sum(p for p in pnls if p > 0)
    gross_loss = -sum(p for p in pnls if p < 0)
    cum = peak = mdd = 0.0
    for p in pnls:
        cum += p
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
    out = {
        "trades": n,
        "wins": len(win_pcts),
        "win_rate": round(len(win_pcts) / n * 100, 1),
        "pnl_usd": round(sum(pnls), 2),
        "avg_win_pct": round(sum(win_pcts) / len(win_pcts), 2) if win_pcts else None,
        "avg_loss_pct": round(sum(loss_pcts) / len(loss_pcts), 2) if loss_pcts else None,
        "expectancy_usd": round(sum(pnls) / n, 2),
        "expectancy_pct": round(sum(pcts) / n, 2),
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
        "max_drawdown_usd": round(mdd, 2),
    }
    if n < MIN_TRADES_TO_JUDGE:
        out["small_sample"] = True
    return out


def breakdown(rows: list[dict]) -> dict[str, dict[str, dict]]:
    out: dict[str, dict[str, dict]] = {}
    for name, key in GROUPS.items():
        groups: dict[str, list[dict]] = {}
        for r in rows:
            groups.setdefault(key(r), []).append(r)
        out[name] = {k: stats(v) for k, v in sorted(groups.items(), key=lambda kv: sum(r["pnl"] or 0 for r in kv[1]))}
    return out


def _bkk_day(ts: str) -> date:
    return datetime.fromisoformat(ts).astimezone(TZ).date()


def periods(now: datetime) -> dict[str, Callable[[dict], bool]]:
    today = now.astimezone(TZ).date()
    yesterday, week_start = today - timedelta(days=1), today - timedelta(days=7)
    return {
        "yesterday": lambda r: _bkk_day(r["closed_at"]) == yesterday,
        "last_7_days": lambda r: week_start <= _bkk_day(r["closed_at"]) < today,
        "all_time": lambda r: True,
    }


def portfolios(db: Database) -> list[str]:
    return [r["mode"] for r in db.query("SELECT DISTINCT mode FROM positions WHERE status='closed' ORDER BY mode")]


def build_performance(db: Database, main_mode: str, stop_loss_pct: float | None,
                      now: datetime | None = None) -> dict[str, Any]:
    now = now or utcnow()
    all_rows = {m: closed_trades(db, m, stop_loss_pct) for m in portfolios(db)}
    rows_by_mode = {m: [r for r in rows if not r["excluded_reason"]] for m, rows in all_rows.items()}
    rows_by_mode.setdefault(main_mode, [])
    out: dict[str, Any] = {
        "generated_at": now.astimezone(TZ).isoformat(timespec="seconds"),
        "timezone": TIMEZONE,
        "main_portfolio": main_mode,
        "min_trades_to_judge": MIN_TRADES_TO_JUDGE,
        "excluded_trades": {m: n for m, rows in all_rows.items() if (n := sum(1 for r in rows if r["excluded_reason"]))},
        "periods": {},
    }
    for name, keep in periods(now).items():
        main_rows = [r for r in rows_by_mode[main_mode] if keep(r)]
        out["periods"][name] = {
            "portfolios": {m: stats([r for r in rows if keep(r)]) for m, rows in rows_by_mode.items()},
            "main_by": breakdown(main_rows),
        }
    return out


def write_performance(report: dict[str, Any], reports_dir: Path) -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / "performance.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def format_performance(report: dict[str, Any], period: str = "all_time") -> str:
    p = report["periods"][period]
    cols = ("trades", "win_rate", "pnl_usd", "avg_win_pct", "avg_loss_pct", "expectancy_usd", "profit_factor")
    head = f"{'':<22}" + "".join(f"{c:>15}" for c in cols)

    def line(label: str, s: dict) -> str:
        mark = " *" if s.get("small_sample") else ""
        return f"{label[:22]:<22}" + "".join(f"{str(s.get(c, '')):>15}" for c in cols) + mark

    lines = [f"period: {period}  (* = fewer than {report['min_trades_to_judge']} trades)", "", "portfolios:", head]
    lines += [line(m, s) for m, s in p["portfolios"].items()]
    for group, buckets in p["main_by"].items():
        lines += ["", f"{report['main_portfolio']} by {group}:", head]
        lines += [line(k, s) for k, s in buckets.items()]
    return "\n".join(lines)
