"""Market books: extra paper portfolios for other asset classes, run inside the same process as the main bot.

config.yaml `books:` names each book. A book has its own market data (markets/bars.py), a trend strategy
(strategies/trend.py), its own cash / positions / equity / kill switch in mode "book:<name>", and its own
exit and sizing rules (any trading key of config.yaml can be overridden, as for shadows).

Books are ALWAYS paper: they use PaperExecutor only, there is no live path, and safety.LIVE_APPROVED_MARKETS
is untouched. A live venue for these markets is a separate decision for the owner. Books send no alerts and
write no agent events; any exception in a book is logged and swallowed so the main bot is never affected.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict

from .agents.sizer import Sizer
from .config import RiskConfig
from .db import Database
from .executors.paper import PaperExecutor
from .markets.bars import BarSource, build_bar_source
from .models import Candidate, CloseReason, TradeIntent, TradeState, utcnow
from .risk import KillSwitch, evaluate_exit
from .shadow import shadow_config, summarize_book
from .strategies.trend import TrendConfig, entry_signal, trend_broken

log = logging.getLogger(__name__)


class BookSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")
    market: str  # crypto_majors | us_etf
    symbols: list[str]
    strategy: TrendConfig = TrendConfig()
    scan_interval_s: float = 300  # strategy check (bars are hourly; no need to look more often)
    manage_interval_s: float = 60  # mark-to-market + SL/trailing/timeout
    reentry_cooldown_minutes: float = 360  # no new entry in a symbol this soon after closing it
    rules: dict[str, Any] = {}  # overrides of config.yaml trading keys (exits, sizing, paper fees, kill switch)


@dataclass
class MarketBook:
    name: str
    spec: BookSpec
    cfg: RiskConfig
    db: Database
    data: BarSource
    clock: Callable[[], float] = time.monotonic
    executor: PaperExecutor = field(init=False)
    _next_scan: float = 0.0
    _next_manage: float = 0.0

    def __post_init__(self) -> None:
        self.mode = f"book:{self.name}"
        self.executor = PaperExecutor(self.db, self.cfg, mode=self.mode)
        self.sizer = Sizer(max_position_pct=self.cfg.max_position_pct, max_open_positions=self.cfg.max_open_positions,
                           cash_buffer_pct=self.cfg.cash_buffer_pct, min_position_quote=self.cfg.min_position_quote)
        self.kill = KillSwitch(self.db, self.mode, self.cfg.daily_loss_kill_switch_pct,
                               self.cfg.total_loss_kill_switch_pct, lambda: float(self.cfg.starting_equity))

    # -- loop --------------------------------------------------------------
    def tick(self) -> None:
        now = self.clock()
        if now >= self._next_manage:
            self._next_manage = now + self.spec.manage_interval_s
            self.manage()
        if now >= self._next_scan:
            self._next_scan = now + self.spec.scan_interval_s
            self.scan()

    def scan(self) -> None:
        if not self.data.is_open():
            return
        st = self.spec.strategy
        held = {p.mint: p for p in self.executor.get_positions()}
        for sym in self.spec.symbols:
            bars = self.data.bars(sym, st.interval, st.bars_needed)
            if sym in held:
                if trend_broken(bars, st):
                    self._close(held[sym], str(CloseReason.SCANNER_INVALIDATED))
                continue
            if self.kill.active or self._cooling_down(sym):
                continue
            ok, facts = entry_signal(bars, st)
            if ok:
                self._enter(sym, facts)

    def manage(self) -> None:
        positions = self.executor.get_positions()
        if positions:
            self.executor.mark_to_market(self.data.quotes([p.mint for p in positions]))
            if self.data.is_open():  # no fills while the exchange is closed
                for pos in self.executor.get_positions():
                    reason = evaluate_exit(pos, self.cfg)
                    if reason is not None:
                        self._close(pos, str(reason))
        eq = self.executor.get_equity()
        self.db.snapshot_equity(self.mode, eq.equity, eq.cash, eq.positions_value)
        if self.kill.update(eq.equity):
            log.warning("book %s kill switch tripped at equity %.2f", self.name, eq.equity)
        if self.kill.active and self.cfg.kill_switch_close_positions and self.data.is_open():
            for pos in self.executor.get_positions():
                self._close(pos, str(CloseReason.KILL_SWITCH))

    # -- orders ------------------------------------------------------------
    def _cooling_down(self, sym: str) -> bool:
        rows = self.db.query("SELECT MAX(closed_at) AS ts FROM positions WHERE mode=? AND mint=? AND status='closed'",
                             (self.mode, sym))
        if not rows or not rows[0]["ts"]:
            return False
        from datetime import datetime

        last = datetime.fromisoformat(rows[0]["ts"])
        return utcnow() - last < timedelta(minutes=self.spec.reentry_cooldown_minutes)

    def _enter(self, sym: str, facts: dict) -> None:
        eq = self.executor.get_equity()
        d = self.sizer.size(eq.equity, eq.cash, len(self.executor.get_positions()))
        buy_price = getattr(self.data, "buy_price", None)
        if d.ok and buy_price is not None:  # a venue that quotes the real route for this size (e.g. Jupiter)
            price, liq = buy_price(sym, d.size_quote), 1e12
        else:
            quote = self.data.quotes([sym]).get(sym)
            if quote is None:
                return
            price, liq = quote.price_usd, quote.liquidity_usd
        c = Candidate(chain=self.data.venue, mint=sym, pair=sym, symbol=self.data.display(sym), source=self.mode,
                      price_usd=price, liquidity_usd=liq, signals=["trend_breakout"],
                      asset_class=self.data.asset_class(sym))
        trade_id = self.db.create_trade(self.mode, sym, c.symbol, sym, self.mode, {**c.summary(), "signal": facts},
                                        asset_class=c.asset_class, venue=c.chain)
        if not d.ok:
            self.db.update_trade(trade_id, state=TradeState.REJECTED, reject_reason=d.reason)
            return
        fill = self.executor.open(TradeIntent(candidate=c, size_quote=d.size_quote, ref_price=c.price_usd,
                                              reason=facts["reason"], trade_id=trade_id))
        if fill.ok:
            self.db.update_trade(trade_id, state=TradeState.OPEN, size_quote=d.size_quote, reason_text=facts["reason"])
        else:
            self.db.update_trade(trade_id, state=TradeState.REJECTED, reject_reason=fill.error)

    def _close(self, pos, reason: str) -> None:
        fill = self.executor.close(pos.id, reason)
        if fill.ok:
            self.db.update_trade(pos.trade_id, state=TradeState.CLOSED, close_reason=reason)

    # -- reporting ---------------------------------------------------------
    def summary(self) -> dict[str, Any]:
        return {**summarize_book(self.name, self.db, self.mode, self.executor, self.cfg),
                "market": self.spec.market, "symbols": [self.data.display(s) for s in self.spec.symbols],
                "kill_switch": self.kill.active}


def build_books(base: RiskConfig, db: Database, sources: dict[str, BarSource] | None = None) -> list[MarketBook]:
    books = []
    for name, raw in base.books.items():
        spec = BookSpec.model_validate(raw)
        cfg = shadow_config(base, f"book {name}", spec.rules)
        data = (sources or {}).get(spec.market) or build_bar_source(spec.market)
        books.append(MarketBook(name, spec, cfg, db, data))
    return books
