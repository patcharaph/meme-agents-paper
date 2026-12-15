"""Shadow portfolios: paper books that see the same candidates as the main bot but trade by their own rules.

Each shadow is a PaperExecutor in mode "shadow:<name>" with its own cash, positions, equity curve and
cooldowns, driven by a variant of the main RiskConfig (config.yaml `shadows:`). It reuses the main bot's scanner
output, Rug Check verdicts (fetched for shadow-only candidates when needed) and price quotes, so A/B
comparisons run on the same market at the same time. Shadows are ALWAYS paper, also when the main bot is live:
they never touch a wallet, never send alerts, and never write to the main bot's event log or orders.

Confirmed entries (`entry_confirm:`): a candidate that passes the shadow's filters and Rug Check is parked, not
bought. At the first price mark at least delay_minutes later it is bought at that price, if the price is at least
min_change_pct above the price it was found at; otherwise it is recorded as REJECTED. Parked candidates live in
memory only: a restart drops them (nothing was bought, so nothing is lost but the test trade).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any

from .agents.sizer import Sizer
from .config import RiskConfig
from .config_version import register
from .db import Database
from .executors.paper import PaperExecutor
from .models import Candidate, Quote, TradeIntent, TradeState, utcnow
from .reports import max_drawdown_pct
from .risk import evaluate_exit
from .scanner.scanner import Scanner

log = logging.getLogger(__name__)

# a shadow may change trading rules, never the plumbing
FORBIDDEN_KEYS = {"mode", "market", "live", "alerts", "rate_limits", "shadows", "books", "quote_currency",
                  "scan_interval_s",
                  "mark_interval_s", "watch_after_close_minutes"}
SCANNER_FORBIDDEN = {"sources", "chain", "dexscreener_queries"}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
    return out


def shadow_config(base: RiskConfig, name: str, overrides: dict[str, Any]) -> RiskConfig:
    bad = sorted(set(overrides) & FORBIDDEN_KEYS)
    bad += sorted(f"scanner.{k}" for k in set(overrides.get("scanner") or {}) & SCANNER_FORBIDDEN)
    if bad:
        raise ValueError(f"shadow {name!r} may not override {bad}")
    data = _merge(base.model_dump(), overrides)
    data["mode"] = "paper"
    data["shadows"] = {}
    data["books"] = {}
    return RiskConfig.model_validate(data)


@dataclass
class Pending:
    candidate: Candidate
    verdict: object
    found_at: datetime
    due: datetime


@dataclass
class ShadowBook:
    name: str
    cfg: RiskConfig
    db: Database
    executor: PaperExecutor = field(init=False)
    sizer: Sizer = field(init=False)
    scanner: Scanner = field(init=False)
    pending: dict[str, Pending] = field(default_factory=dict)  # mint -> parked candidate (entry_confirm)

    def __post_init__(self) -> None:
        self.mode = f"shadow:{self.name}"
        self.config_version = register(self.db, self.cfg, self.mode)
        self.executor = PaperExecutor(self.db, self.cfg, mode=self.mode)
        self.sizer = Sizer(max_position_pct=self.cfg.max_position_pct, max_open_positions=self.cfg.max_open_positions,
                           cash_buffer_pct=self.cfg.cash_buffer_pct, min_position_quote=self.cfg.min_position_quote)
        held = lambda mint: mint in self.pending or mint in {p.mint for p in self.executor.get_positions()}  # noqa: E731
        self.scanner = Scanner([], self.cfg.scanner, last_seen=lambda m: self.db.last_seen_mint(m, self.mode),
                               is_held=held, last_stopped=lambda m: self.db.last_stop_loss(m, self.mode))

    # -- entries -----------------------------------------------------------
    def wants(self, c: Candidate, now: datetime) -> bool:
        ok, _ = self.scanner.check(c, now)
        return ok

    def enter(self, c: Candidate, verdict, now: datetime | None = None) -> None:
        ec = self.cfg.entry_confirm
        if ec is not None and verdict.passed:
            now = now or utcnow()
            self.pending[c.mint] = Pending(c, verdict, now, now + timedelta(minutes=ec.delay_minutes))
            return
        self._enter_now(c, verdict)

    def _enter_now(self, c: Candidate, verdict, reject_reason: str | None = None) -> None:
        trade_id = self.db.create_trade(self.mode, c.mint, c.symbol, c.pair, c.source, c.summary(),
                                        asset_class=c.asset_class, venue=c.chain,
                                        config_version=self.config_version)
        if not verdict.passed:
            self.db.update_trade(trade_id, state=TradeState.REJECTED, reject_reason="; ".join(verdict.reasons))
            return
        if reject_reason:
            self.db.update_trade(trade_id, state=TradeState.REJECTED, reject_reason=reject_reason)
            return
        eq = self.executor.get_equity()
        d = self.sizer.size(eq.equity, eq.cash, len(self.executor.get_positions()))
        if not d.ok:
            self.db.update_trade(trade_id, state=TradeState.REJECTED, reject_reason=d.reason)
            return
        fill = self.executor.open(TradeIntent(candidate=c, size_quote=d.size_quote, ref_price=self.executor.price_of(c),
                                              reason=d.reason, trade_id=trade_id))
        if fill.ok:
            self.db.update_trade(trade_id, state=TradeState.OPEN, size_quote=d.size_quote)
        else:
            self.db.update_trade(trade_id, state=TradeState.REJECTED, reject_reason=fill.error)

    # -- management --------------------------------------------------------
    def mints(self) -> list[str]:
        return [p.mint for p in self.executor.get_positions()] + list(self.pending)

    def _confirm_pending(self, quotes: dict[str, Quote] | None, now: datetime) -> None:
        ec = self.cfg.entry_confirm
        if ec is None:
            return
        for mint, pe in list(self.pending.items()):
            if now < pe.due:
                continue
            c, q = pe.candidate, (quotes or {}).get(mint)
            if q is None or q.price_usd <= 0:
                if now >= pe.due + timedelta(minutes=ec.max_wait_extra_minutes):
                    del self.pending[mint]
                    self._enter_now(c, pe.verdict, "entry not confirmed: no price after the wait")
                continue
            del self.pending[mint]
            change = (q.price_usd / c.price_usd - 1) * 100 if c.price_usd > 0 else None
            waited = (now - pe.found_at).total_seconds() / 60
            if ec.min_change_pct is not None and (change is None or change < ec.min_change_pct):
                self._enter_now(c, pe.verdict, f"entry not confirmed: {change:+.1f}% after {waited:.0f}m "
                                               f"< {ec.min_change_pct:+.1f}%" if change is not None
                                else "entry not confirmed: no reference price")
                continue
            # buy at the price now; liquidity too (paper slippage uses it)
            now_c = replace(c, price_usd=q.price_usd, liquidity_usd=q.liquidity_usd or c.liquidity_usd,
                            price_native=q.price_native or c.price_native,
                            signals=c.signals + [f"confirmed {change:+.1f}% after {waited:.0f}m"
                                                 if change is not None else f"after {waited:.0f}m"])
            self._enter_now(now_c, pe.verdict)

    def manage(self, quotes: dict[str, Quote] | None, now: datetime | None = None) -> None:
        if quotes:
            self.executor.mark_to_market(quotes)
        try:
            self._confirm_pending(quotes, now or utcnow())
        except Exception:  # noqa: BLE001 - parked entries must not stop exits
            log.exception("shadow %s entry confirmation failed", self.name)
        for pos in self.executor.get_positions():
            reason = evaluate_exit(pos, self.cfg)
            if reason is None:
                continue
            fill = self.executor.close(pos.id, str(reason))
            if fill.ok:
                self.db.update_trade(pos.trade_id, state=TradeState.CLOSED, close_reason=str(reason))
        eq = self.executor.get_equity()
        self.db.snapshot_equity(self.mode, eq.equity, eq.cash, eq.positions_value)

    # -- reporting ---------------------------------------------------------
    def summary(self) -> dict[str, Any]:
        return summarize_book(self.name, self.db, self.mode, self.executor, self.cfg)


def summarize_book(name: str, db: Database, mode: str, executor: PaperExecutor, cfg: RiskConfig) -> dict[str, Any]:
    """One dashboard row for a paper book (shadow or market book)."""
    excluded = db.excluded_trades()
    closed = [p for p in db.closed_positions(mode) if p["trade_id"] not in excluded]
    excluded_pnl = sum(p["pnl"] or 0 for p in db.closed_positions(mode) if p["trade_id"] in excluded)
    wins = sum(1 for p in closed if (p["pnl"] or 0) > 0)
    eq = executor.get_equity()
    series = [r["equity"] for r in db.equity_series(mode, limit=100_000)]
    start = float(cfg.starting_equity)
    equity = eq.equity - excluded_pnl  # as if excluded trades never happened (their size freed no other trade)
    return {
        "name": name,
        "equity": round(equity, 4),
        "pnl_total": round(equity - start, 4),
        "pnl_total_pct": round((equity - start) / start * 100, 3) if start else None,
        "excluded_trades": len(db.closed_positions(mode)) - len(closed),
        "excluded_pnl": round(excluded_pnl, 4),
        "trades": len(closed),
        "wins": wins,
        "win_rate": round(wins / len(closed) * 100, 2) if closed else None,
        "open_positions": len(executor.get_positions()),
        "max_drawdown": round(max_drawdown_pct(series), 3),
        "exits": _count(p["close_reason"] for p in closed),
    }


def _count(xs) -> dict[str, int]:
    out: dict[str, int] = {}
    for x in xs:
        out[x or "?"] = out.get(x or "?", 0) + 1
    return dict(sorted(out.items()))


def build_shadows(base: RiskConfig, db: Database) -> list[ShadowBook]:
    return [ShadowBook(name, shadow_config(base, name, over or {}), db) for name, over in base.shadows.items()]

