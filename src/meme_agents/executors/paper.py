"""PaperExecutor: simulated fills from fetched prices with a fee + slippage model. No wallet, no keys."""

from __future__ import annotations

import json
from datetime import datetime, timedelta

from ..config import RiskConfig
from ..db import Database
from ..models import Candidate, Fill, Position, Quote, TradeIntent, utcnow
from .base import EquityView, slippage_estimate_pct


# Jupiter charges its higher platform fee on tokens younger than 24h; pool age stands in for token age here
NEW_TOKEN_AGE = timedelta(hours=24)


class PaperExecutor:
    mode = "paper"

    def __init__(self, db: Database, cfg: RiskConfig, mode: str = "paper"):
        self.db = db
        self.cfg = cfg
        self.mode = mode  # "paper", or "shadow:<name>" for a shadow portfolio (own cash, positions, equity)
        self.currency = cfg.quote_currency
        self._cash_key = f"{mode}:cash"
        if self.db.get(self._cash_key) is None:
            self.db.set(self._cash_key, float(cfg.starting_equity))

    # -- state -----------------------------------------------------------
    @property
    def cash(self) -> float:
        return float(self.db.get(self._cash_key))

    def _set_cash(self, v: float) -> None:
        self.db.set(self._cash_key, v)

    def get_positions(self) -> list[Position]:
        return self.db.open_positions(self.mode)

    def get_equity(self) -> EquityView:
        pv = sum(p.market_value for p in self.get_positions())
        cash = self.cash
        return EquityView(equity=cash + pv, cash=cash, positions_value=pv, currency=self.currency)

    def price_of(self, c: Candidate) -> float:
        return c.price_usd

    def quote_price(self, q: Quote) -> float:
        """A price observation in this executor's quote units (USD per token)."""
        return q.price_usd

    def mark_to_market(self, quotes: dict[str, Quote]) -> None:
        for p in self.get_positions():
            q = quotes.get(p.mint)
            if q and q.price_usd > 0:
                self.db.mark_position(p.id, q.price_usd, max(p.high_water, q.price_usd), q.liquidity_usd)

    def _slippage(self, notional: float, liquidity: float) -> float:
        pc = self.cfg.paper
        return slippage_estimate_pct(notional, liquidity, pc.base_slippage_pct, pc.impact_multiplier)

    def _fee(self, notional: float, new_token: bool = False) -> float:
        pc = self.cfg.paper
        platform = pc.platform_fee_pct_new_token if new_token else pc.platform_fee_pct
        return notional * (pc.fee_pct + platform + pc.network_fee_pct) / 100 + pc.network_fee_quote

    def _new_token_at_close(self, trade_id: int) -> bool:
        t = self.db.trade(trade_id)
        try:
            created = json.loads(t["candidate_json"]).get("pool_created_at") if t else None
        except (TypeError, ValueError):
            created = None
        return bool(created) and (utcnow() - datetime.fromisoformat(created)) < NEW_TOKEN_AGE

    # -- orders ----------------------------------------------------------
    def open(self, intent: TradeIntent) -> Fill:
        c = intent.candidate
        size = intent.size_quote
        ref = intent.ref_price
        base = Fill(ok=False, side="buy", mint=c.mint, ref_price=ref, notional=size)
        if ref <= 0:
            base.error = "no reference price"
            return base
        if size > self.cash:
            base.error = f"insufficient paper cash {self.cash:.2f} < {size:.2f}"
            return base
        slip = self._slippage(size, c.liquidity_usd)
        base.slippage_pct = slip
        if slip > self.cfg.max_slippage_pct:
            base.error = f"estimated slippage {slip:.2f}% > cap {self.cfg.max_slippage_pct}%"
            base.extra["rejected"] = True
            return base
        age = c.age_minutes()
        fee = self._fee(size, new_token=age is not None and age < NEW_TOKEN_AGE.total_seconds() / 60)
        notional = size - fee
        fill_price = ref * (1 + slip / 100)
        qty = notional / fill_price
        self._set_cash(self.cash - size)
        pid = self.db.insert_position(self.mode, intent.trade_id or 0, c.mint, c.symbol, c.pair, qty, fill_price,
                                      size, c.liquidity_usd)
        return Fill(ok=True, side="buy", mint=c.mint, ref_price=ref, fill_price=fill_price, qty=qty,
                    notional=notional, fee=fee, slippage_pct=slip, position_id=pid)

    def close(self, position_id: int, reason: str) -> Fill:
        pos = next((p for p in self.get_positions() if p.id == position_id), None)
        if pos is None:
            return Fill(ok=False, side="sell", mint="", error=f"position {position_id} not open")
        ref = pos.last_price
        gross_ref = pos.qty * ref
        slip = self._slippage(gross_ref, pos.liquidity_usd)
        fill = Fill(ok=False, side="sell", mint=pos.mint, ref_price=ref, qty=pos.qty, slippage_pct=slip,
                    position_id=pos.id)
        cap = self.cfg.max_exit_slippage_pct  # exits get a wider (still bounded) cap than entries
        if slip > cap:
            # never close "in the dark": refuse, log, alert, and retry next tick
            fill.error = f"estimated exit slippage {slip:.2f}% > exit cap {cap}%"
            fill.extra["rejected"] = True
            return fill
        fill_price = ref * (1 - slip / 100)
        gross = pos.qty * fill_price
        fee = self._fee(gross, new_token=self._new_token_at_close(pos.trade_id))
        proceeds = gross - fee
        pnl = proceeds - pos.cost
        self._set_cash(self.cash + proceeds)
        self.db.close_position(pos.id, fill_price, proceeds, pnl, reason)
        fill.ok = True
        fill.fill_price = fill_price
        fill.notional = gross
        fill.fee = fee
        fill.extra.update(proceeds=proceeds, pnl=pnl, trade_id=pos.trade_id)
        return fill
