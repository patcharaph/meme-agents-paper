"""Replay exit rules over recorded price ticks: "what if SL/TP/trailing/timeout had been set differently?"

For each closed position that has ticks, walk its price path from entry and apply risk.evaluate_exit with a
variant config, exactly as the live loop does at each mark. Entries are the real ones (same tokens, same entry
prices); only the exit rules change. Every variant, the baseline included, is costed with the same paper fee
model, so the comparison is apples to apples.

Limits, reported in the output rather than hidden:
- Ticks exist at the bot's mark interval (10 s). Moves between ticks are invisible to replay, as to the bot.
- A variant that would have held past the end of the recorded path exits at the last tick ("truncated").
  Prices keep being recorded after a close until watch_after_close_minutes after the entry, which covers any
  variant whose timeout is not longer than that.
- Entry filters are NOT replayed (a variant cannot add or drop trades), and slippage is the paper model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .config import RiskConfig
from .db import Database
from .models import Position
from .risk import evaluate_exit


@dataclass
class TradeResult:
    position_id: int
    symbol: str
    reason: str  # close reason, or "truncated" / "open_at_end"
    exit_price: float
    ret_pct: float  # after the paper round-trip cost model


@dataclass
class VariantResult:
    name: str
    trades: list[TradeResult] = field(default_factory=list)

    @property
    def n(self) -> int:
        return len(self.trades)

    @property
    def wins(self) -> int:
        return sum(t.ret_pct > 0 for t in self.trades)

    @property
    def total_ret_pct(self) -> float:
        """Sum of per-trade returns: P/L of equal-size trades, in % of one trade's size."""
        return sum(t.ret_pct for t in self.trades)

    @property
    def truncated(self) -> int:
        return sum(t.reason == "truncated" for t in self.trades)

    def by_reason(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for t in self.trades:
            out[t.reason] = out.get(t.reason, 0) + 1
        return dict(sorted(out.items()))


def round_trip_cost_pct(cfg: RiskConfig, liquidity_usd: float, size: float, new_token: bool) -> float:
    """Fees both sides plus the paper slippage estimate on both sides, in % of the trade."""
    pc = cfg.paper
    fee = pc.fee_pct + (pc.platform_fee_pct_new_token if new_token else pc.platform_fee_pct) + pc.network_fee_pct
    slip = pc.base_slippage_pct + (pc.impact_multiplier * size / (liquidity_usd / 2) * 100 if liquidity_usd > 0 else 0)
    return 2 * (fee + slip)


def replay_position(row: dict, ticks: list[dict], cfg: RiskConfig, new_token: bool) -> TradeResult:
    entry = float(row["entry_price"])
    opened = datetime.fromisoformat(row["opened_at"])
    pos = Position(id=row["id"], trade_id=row["trade_id"], mint=row["mint"], symbol=row["symbol"] or "?",
                   pair=row["pair"] or "", qty=row["qty"], entry_price=entry, cost=row["cost"], opened_at=opened,
                   high_water=entry, last_price=entry, liquidity_usd=row["liquidity_usd"] or 0.0)
    cost = round_trip_cost_pct(cfg, pos.liquidity_usd, row["cost"], new_token)
    reason, exit_price = "truncated", entry
    for t in ticks:
        ts = datetime.fromisoformat(t["ts"])
        if ts < opened:
            continue
        pos.last_price = float(t["price"])
        pos.high_water = max(pos.high_water, pos.last_price)
        exit_price = pos.last_price
        r = evaluate_exit(pos, cfg, now=ts)
        if r is not None:
            reason = str(r)
            break
    return TradeResult(pos.id, pos.symbol, reason, exit_price, (exit_price / entry - 1) * 100 - cost)


def load_closed_with_ticks(db: Database, mode: str) -> tuple[list[tuple[dict, list[dict], bool]], int]:
    """([(position row, ticks, new_token)], number of closed positions skipped).

    Skipped: fewer than 2 ticks, or no tick while the position was open (e.g. it closed before tick recording
    was deployed and only post-close prices exist): replaying those would invent the path that mattered.
    """
    rows = db.query("SELECT p.*, t.candidate_json FROM positions p JOIN trades t ON t.id=p.trade_id "
                    "WHERE p.mode=? AND p.status='closed' AND p.entry_price>0 ORDER BY p.id", (mode,))
    out, skipped = [], 0
    for r in rows:
        ticks = db.ticks(r["id"])
        opened = datetime.fromisoformat(r["opened_at"])
        closed = datetime.fromisoformat(r["closed_at"]) if r["closed_at"] else None
        held = [t for t in ticks if datetime.fromisoformat(t["ts"]) >= opened
                and (closed is None or datetime.fromisoformat(t["ts"]) <= closed)]
        if len(ticks) < 2 or not held:
            skipped += 1
            continue
        out.append((r, ticks, _new_token(r)))
    return out, skipped


def _new_token(row: dict) -> bool:
    import json

    try:
        created = json.loads(row["candidate_json"] or "{}").get("pool_created_at")
        return bool(created) and (datetime.fromisoformat(row["opened_at"])
                                  - datetime.fromisoformat(created)).total_seconds() < 24 * 3600
    except (TypeError, ValueError):
        return False


def run(db: Database, mode: str, variants: dict[str, RiskConfig]) -> tuple[list[VariantResult], int]:
    data, skipped = load_closed_with_ticks(db, mode)
    results = []
    for name, cfg in variants.items():
        vr = VariantResult(name)
        for row, ticks, new in data:
            vr.trades.append(replay_position(row, ticks, cfg, new))
        results.append(vr)
    return results, skipped


EXIT_KEYS = ("stop_loss_pct", "take_profit_pct", "trailing_stop_pct", "trailing_activate_pct",
             "trailing_floor_pct", "max_hold_minutes")


def parse_variant(spec: str, base: RiskConfig) -> tuple[str, RiskConfig]:
    """'name:key=value,key=value' -> (name, config copy). Only exit-rule keys are accepted."""
    name, _, body = spec.partition(":")
    upd: dict = {}
    for part in filter(None, (p.strip() for p in body.split(","))):
        k, _, v = part.partition("=")
        if k not in EXIT_KEYS:
            raise ValueError(f"replay can only vary exit rules {EXIT_KEYS}, not {k!r}")
        upd[k] = None if v.lower() in ("", "none", "null", "off") else float(v)
    cfg = RiskConfig.model_validate({**base.model_dump(), **upd})
    return name or "variant", cfg


def format_table(results: list[VariantResult], skipped: int) -> str:
    lines = [f"{'variant':16} {'trades':>6} {'wins':>5} {'win%':>6} {'sum ret%':>9} {'avg%':>7} {'trunc':>5}  exits"]
    for r in results:
        wr = r.wins / r.n * 100 if r.n else 0.0
        avg = r.total_ret_pct / r.n if r.n else 0.0
        exits = ", ".join(f"{k} {v}" for k, v in r.by_reason().items())
        lines.append(f"{r.name[:16]:16} {r.n:6} {r.wins:5} {wr:6.1f} {r.total_ret_pct:9.1f} {avg:7.2f} "
                     f"{r.truncated:5}  {exits}")
    lines.append(f"(closed positions skipped, no price path while held: {skipped}; returns are after the paper cost "
                 "model; 'sum ret%' = P/L of equal-size trades in % of one trade)")
    return "\n".join(lines)
