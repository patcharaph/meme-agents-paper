"""Market books: extra paper portfolios for other asset classes, run inside the same process as the main bot.

config.yaml `books:` names each book. A book has its own market data (markets/bars.py), a trend strategy
(strategies/trend.py), its own cash / positions / equity / kill switch in mode "book:<name>", and its own
exit and sizing rules (any trading key of config.yaml can be overridden, as for shadows).

Short books (side: short) model a perp-style short with a MIRROR price: each position is stored and managed as a
long on s = 2*A - P - borrow, where A is the entry fill and P the real price to buy back (the cover price). So
s falls exactly as much as P rises, the shared SL / trailing / timeout rules keep working unchanged, and P/L
equals a short's P/L minus fees and the accrued borrow fee. Stored prices of short positions are mirror prices
(the trade's candidate_json says so); the real prices are in the signal facts and the marks' notes.

Books are ALWAYS paper: they use PaperExecutor only, there is no live path, and safety.LIVE_APPROVED_MARKETS
is untouched. A live venue for these markets is a separate decision for the owner. Books send no alerts and
write no agent events; any exception in a book is logged and swallowed so the main bot is never affected.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict

from .agents.sizer import Sizer
from .config import RiskConfig
from .config_version import register
from .db import Database
from .executors.paper import PaperExecutor
from .markets.bars import BarSource, build_bar_source
from .models import Candidate, CloseReason, Quote, TradeIntent, TradeState, utcnow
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
    side: Literal["long", "short"] = "long"
    # short only: borrow cost accrued while held, % of the entry notional per hour. Used when the venue has no
    # live rate (data.short_borrow_pct_per_hour), or when fetching it fails and no rate was seen yet.
    borrow_fee_pct_per_hour: float = 0.0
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
        self.config_version = register(self.db, self.cfg, self.mode)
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
                if trend_broken(bars, st, self.spec.side):
                    self._close(held[sym], str(CloseReason.SCANNER_INVALIDATED))
                continue
            if self.kill.active or self._cooling_down(sym):
                continue
            ok, facts = entry_signal(bars, st, self.spec.side)
            if ok:
                self._enter(sym, facts)

    def manage(self) -> None:
        positions = self.executor.get_positions()
        if positions:
            if self.spec.side == "short":
                self.executor.mark_to_market(self._mirror_quotes(positions))
            else:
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

    # -- shorts ------------------------------------------------------------
    def _cover_price(self, pos) -> float | None:
        """Real price to buy back this position's tokens now."""
        buy_price = getattr(self.data, "buy_price", None)
        if buy_price is not None:
            return buy_price(pos.mint, pos.qty * pos.entry_price)
        q = self.data.quotes([pos.mint]).get(pos.mint)
        return q.price_usd if q else None

    def _borrow_rate(self, sym: str, last: float | None) -> tuple[float, str]:
        """(% per hour, source). Live venue rate if available; else the last seen rate; else the config value."""
        live = getattr(self.data, "short_borrow_pct_per_hour", None)
        if live is not None:
            try:
                return float(live(sym)), "live"
            except Exception as e:  # noqa: BLE001 - a missing rate must not stop marking the position
                log.warning("book %s: borrow rate for %s unavailable (%s)", self.name, sym, e)
                if last is not None:
                    return last, "last_seen"
        return self.spec.borrow_fee_pct_per_hour, "config"

    def _accrue_borrow(self, p) -> float:
        """Accrued borrow cost per token since entry, integrating the (changing) hourly rate between marks.
        Kept in kv so it survives restarts."""
        key = f"borrow:{self.mode}:{p.id}"
        st = self.db.get(key) or {"accrued": 0.0, "ts": p.opened_at.isoformat(), "rate": None, "source": None}
        now = utcnow()
        rate, source = self._borrow_rate(p.mint, st.get("rate"))
        from datetime import datetime

        hours = max((now - datetime.fromisoformat(st["ts"])).total_seconds() / 3600, 0.0)
        st = {"accrued": st["accrued"] + p.entry_price * rate / 100 * hours, "ts": now.isoformat(),
              "rate": rate, "source": source}
        self.db.set(key, st)
        return st["accrued"]

    def borrow_state(self, position_id: int) -> dict | None:
        return self.db.get(f"borrow:{self.mode}:{position_id}")

    def _mirror_quotes(self, positions) -> dict[str, Quote]:
        out = {}
        for p in positions:
            cover = self._cover_price(p)
            if cover is None:
                continue
            borrow = self._accrue_borrow(p)
            # floor: a mirror price at or below zero means the short lost its whole margin
            out[p.mint] = Quote(mint=p.mint, price_usd=max(2 * p.entry_price - cover - borrow, p.entry_price * 1e-6),
                                liquidity_usd=1e12)
        return out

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
        if self.spec.side == "short":  # a short opens by selling: use the sell-side price (= quotes())
            quote = self.data.quotes([sym]).get(sym)
            if quote is None:
                return
            price, liq = quote.price_usd, quote.liquidity_usd
            rate, source = self._borrow_rate(sym, None)
            facts = {**facts, "real_entry_price": price, "borrow_pct_per_hour_at_entry": rate,
                     "borrow_rate_source": source,
                     "note": "short: position prices are mirror prices 2*entry - cover_price - accrued borrow "
                             "(kv borrow:<mode>:<position id>)"}
        elif d.ok and buy_price is not None:  # a venue that quotes the real route for this size (e.g. Jupiter)
            price, liq = buy_price(sym, d.size_quote), 1e12
        else:
            quote = self.data.quotes([sym]).get(sym)
            if quote is None:
                return
            price, liq = quote.price_usd, quote.liquidity_usd
        c = Candidate(chain=self.data.venue, mint=sym, pair=sym, symbol=self.data.display(sym), source=self.mode,
                      price_usd=price, liquidity_usd=liq,
                      signals=["trend_breakdown_short" if self.spec.side == "short" else "trend_breakout"],
                      asset_class=self.data.asset_class(sym))
        trade_id = self.db.create_trade(self.mode, sym, c.symbol, sym, self.mode, {**c.summary(), "signal": facts},
                                        asset_class=c.asset_class, venue=c.chain,
                                        config_version=self.config_version)
        if not d.ok:
            self.db.update_trade(trade_id, state=TradeState.REJECTED, reject_reason=d.reason)
            return
        ref = c.price_usd
        if self.spec.side == "short":
            # PaperExecutor fills buys at ref*(1+slip); a short SELLS, so its fill must be price*(1-slip)
            slip = self.executor._slippage(d.size_quote, c.liquidity_usd) / 100
            ref = c.price_usd * (1 - slip) / (1 + slip)
        fill = self.executor.open(TradeIntent(candidate=c, size_quote=d.size_quote, ref_price=ref,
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
                "market": self.spec.market, "side": self.spec.side, "symbols": [self.data.display(s) for s in self.spec.symbols],
                "kill_switch": self.kill.active}


def build_books(base: RiskConfig, db: Database, sources: dict[str, BarSource] | None = None) -> list[MarketBook]:
    books = []
    for name, raw in base.books.items():
        spec = BookSpec.model_validate(raw)
        cfg = shadow_config(base, f"book {name}", spec.rules)
        if cfg.entry_confirm is not None:
            raise ValueError(f"book {name!r}: entry_confirm is for meme shadows only")
        data = (sources or {}).get(spec.market) or build_bar_source(spec.market)
        books.append(MarketBook(name, spec, cfg, db, data))
    return books
