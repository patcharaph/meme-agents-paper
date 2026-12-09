"""Logger agent: records every candidate, rejection, open, close and failure in SQLite with facts + reason text.

The reason text comes from the ReasonWriter but is always stored next to the raw facts it was written from.
"""

from __future__ import annotations

import json
from typing import Any

from .http import redact

from .db import Database
from .models import Candidate, Fill, TradeState
from .reasons import ReasonWriter


ERROR_CODES = (  # (substring, short code) - first match wins; codes are what daily-summary.json publishes
    ("kill switch", "kill_switch"),
    ("total loss", "kill_switch"),
    ("rugcheck unavailable", "rugcheck_unavailable"),
    ("price feed", "price_feed_unavailable"),
    ("source", "scanner_source_unavailable"),
    ("rpc", "rpc_error"),
    ("signature", "tx_unconfirmed"),
    ("round failed", "pipeline_exception"),
)


def classify_error(message: str) -> str:
    m = message.lower()
    return next((code for frag, code in ERROR_CODES if frag in m), "other")


class TradeLogger:
    name = "logger"

    def __init__(self, db: Database, writer: ReasonWriter, mode: str, currency: str,
                 config_version: str | None = None):
        self.db = db
        self.config_version = config_version
        self.writer = writer
        self.mode = mode
        self.currency = currency

    def _event(self, agent: str, kind: str, facts: dict[str, Any], trade_id: int | None, mint: str | None) -> str:
        text = self.writer.write(kind, facts)
        self.db.add_event(agent, kind, text, trade_id=trade_id, mint=mint, data=facts)
        return text

    def info(self, agent: str, kind: str, message: str, data: dict | None = None) -> None:
        self.db.add_event(agent, kind, message, data=data)

    def error(self, agent: str, message: str, data: dict | None = None, code: str | None = None) -> None:
        message = redact(message)
        self.db.add_event(agent, "error", message, data=data)
        self.db.set("last_error", {"agent": agent, "message": message, "code": code or classify_error(message)})

    def reconciled(self, trade_id: int, symbol: str, kind: str, message: str, data: dict) -> None:
        self.db.add_event("executor", kind, redact(message), trade_id=trade_id, data=data)

    # -- pipeline stages -------------------------------------------------
    def candidate(self, c: Candidate) -> int:
        trade_id = self.db.create_trade(self.mode, c.mint, c.symbol, c.pair, c.source, c.summary(),
                                        asset_class=c.asset_class, venue=c.chain,
                                        config_version=self.config_version)
        self._event("scanner", "candidate", {
            "symbol": c.symbol, "mint": c.mint, "source": c.source, "signals": c.signals,
            "liquidity_usd": c.liquidity_usd, "volume_h1": c.volume_usd.get("h1", 0.0),
        }, trade_id, c.mint)
        return trade_id

    def rug_result(self, trade_id: int, c: Candidate, passed: bool, reasons: list[str], facts: dict) -> None:
        self.db.update_trade(trade_id, rug_json=json.dumps(facts, default=str))
        kind = "rug_pass" if passed else "rug_reject"
        text = self._event("rug_check", kind, {"symbol": c.symbol, "reasons": reasons, **facts}, trade_id, c.mint)
        if not passed:
            self.db.update_trade(trade_id, state=TradeState.REJECTED, reject_reason="; ".join(reasons),
                                 reason_text=text)

    def failed(self, trade_id: int, agent: str, c: Candidate, error: str) -> None:
        error = redact(error)
        self.db.add_event(agent, "failed", f"{c.symbol}: {error}", trade_id=trade_id, mint=c.mint)
        self.db.update_trade(trade_id, state=TradeState.FAILED, reject_reason=error)
        self.db.set("last_error", {"agent": agent, "message": error, "code": classify_error(error)})

    def size_result(self, trade_id: int, c: Candidate, ok: bool, size: float, reason: str) -> None:
        if ok:
            self.db.add_event("sizer", "sized", f"{c.symbol}: {reason}", trade_id=trade_id, mint=c.mint,
                              data={"size": size, "currency": self.currency})
            self.db.update_trade(trade_id, state=TradeState.SIZED, size_quote=size)
        else:
            text = self._event("sizer", "size_reject", {"symbol": c.symbol, "reason": reason}, trade_id, c.mint)
            self.db.update_trade(trade_id, state=TradeState.REJECTED, reject_reason=reason, reason_text=text)

    def opened(self, trade_id: int, c: Candidate, fill: Fill, size: float, equity_after: float) -> str:
        facts = {
            "symbol": c.symbol, "size": size, "currency": self.currency, "fill_price": fill.fill_price,
            "ref_price": fill.ref_price, "slippage_pct": round(fill.slippage_pct, 4), "fee": fill.fee,
            "qty": fill.qty, "signature": fill.signature,
        }
        text = self._event("executor", "open", facts, trade_id, c.mint)
        self.db.add_order(self.mode, trade_id=trade_id, position_id=fill.position_id, side="buy", status="filled",
                          mint=c.mint, ref_price=fill.ref_price, fill_price=fill.fill_price, qty=fill.qty,
                          notional=fill.notional, fee=fill.fee, slippage_pct=fill.slippage_pct,
                          signature=fill.signature, reason=text, equity_after=equity_after)
        self.db.update_trade(trade_id, state=TradeState.OPEN, reason_text=text)
        return text

    def open_refused(self, trade_id: int, c: Candidate, fill: Fill, equity_after: float) -> str:
        status = "rejected" if fill.extra.get("rejected") else "failed"
        text = self._event("executor", "open_reject", {"symbol": c.symbol, "error": fill.error}, trade_id, c.mint)
        self.db.add_order(self.mode, trade_id=trade_id, side="buy", status=status, mint=c.mint,
                          ref_price=fill.ref_price, slippage_pct=fill.slippage_pct if fill.slippage_pct != float("inf") else None,
                          notional=fill.notional, signature=fill.signature, error=fill.error, reason=text,
                          equity_after=equity_after)
        state = TradeState.REJECTED if status == "rejected" else TradeState.FAILED
        self.db.update_trade(trade_id, state=state, reject_reason=fill.error, reason_text=text)
        return text

    def closed(self, trade_id: int, symbol: str, entry_price: float, fill: Fill, reason: str, equity_after: float) -> str:
        facts = {
            "symbol": symbol, "reason": reason, "fill_price": fill.fill_price, "entry_price": entry_price,
            "pnl": fill.extra.get("pnl"), "fee": fill.fee, "slippage_pct": round(fill.slippage_pct, 4),
            "currency": self.currency, "signature": fill.signature,
        }
        text = self._event("executor", "close", facts, trade_id, fill.mint)
        self.db.add_order(self.mode, trade_id=trade_id, position_id=fill.position_id, side="sell", status="filled",
                          mint=fill.mint, ref_price=fill.ref_price, fill_price=fill.fill_price, qty=fill.qty,
                          notional=fill.notional, fee=fill.fee, slippage_pct=fill.slippage_pct,
                          signature=fill.signature, reason=text, equity_after=equity_after)
        self.db.update_trade(trade_id, state=TradeState.CLOSED, close_reason=reason)
        return text

    def close_refused(self, trade_id: int, symbol: str, fill: Fill, reason: str, equity_after: float) -> str:
        text = self._event("executor", "close_reject", {"symbol": symbol, "reason": reason, "error": fill.error},
                           trade_id, fill.mint)
        slip = fill.slippage_pct if fill.slippage_pct != float("inf") else None
        self.db.add_order(self.mode, trade_id=trade_id, position_id=fill.position_id, side="sell",
                          status="rejected" if fill.extra.get("rejected") else "failed", mint=fill.mint,
                          ref_price=fill.ref_price, qty=fill.qty, slippage_pct=slip, signature=fill.signature,
                          error=fill.error, reason=text, equity_after=equity_after)
        return text
