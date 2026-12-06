"""LiveExecutor: real swaps on Solana through Jupiter Swap API v2, quoted in SOL.

Same interface as PaperExecutor. Every fill is confirmed on our own RPC before it is recorded. A quote whose
price impact exceeds max_slippage_pct is never signed; slippageBps is pinned to the same cap so the on-chain
minimum-out enforces it too. There is no deposit/top-up code anywhere in this project.
"""

from __future__ import annotations

import logging
import time
from typing import Callable

from solders.keypair import Keypair

from ..config import RiskConfig
from ..db import Database
from ..http import SourceError
from ..models import Candidate, Fill, Position, Quote, TradeIntent
from ..scanner.dexscreener import SOL_MINT
from .base import EquityView
from .jupiter import RETRYABLE_EXECUTE_CODES, JupiterClient, JupiterOrder, sign_transaction
from .solana_rpc import LAMPORTS_PER_SOL, SolanaRpc

log = logging.getLogger(__name__)


class LiveExecutor:
    mode = "live"
    currency = "SOL"

    def __init__(
        self,
        db: Database,
        cfg: RiskConfig,
        keypair: Keypair,
        rpc: SolanaRpc,
        jupiter: JupiterClient,
        sol_usd: Callable[[], float],
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.db, self.cfg, self.keypair, self.rpc, self.jupiter = db, cfg, keypair, rpc, jupiter
        self.owner = str(keypair.pubkey())
        self._sol_usd_fn = sol_usd
        self._sol_usd: float | None = None
        self._sleep = sleep
        self._balance_cache: tuple[float, float] | None = None  # (monotonic ts, SOL)

    # -- prices ------------------------------------------------------------
    def sol_usd(self) -> float:
        if self._sol_usd is None:
            self._sol_usd = self._sol_usd_fn()
        return self._sol_usd

    def price_of(self, c: Candidate) -> float:
        return c.price_usd / self.sol_usd()

    def mark_to_market(self, quotes: dict[str, Quote]) -> None:
        self._sol_usd = self._sol_usd_fn()  # refresh once per tick
        for p in self.get_positions():
            q = quotes.get(p.mint)
            if q and q.price_usd > 0:
                px = q.price_usd / self._sol_usd
                self.db.mark_position(p.id, px, max(p.high_water, px), q.liquidity_usd)

    # -- state -------------------------------------------------------------
    def wallet_sol(self, fresh: bool = False) -> float:
        now = time.monotonic()
        if not fresh and self._balance_cache and now - self._balance_cache[0] < 5:
            return self._balance_cache[1]
        sol = self.rpc.get_balance_lamports(self.owner) / LAMPORTS_PER_SOL
        self._balance_cache = (now, sol)
        return sol

    def get_positions(self) -> list[Position]:
        return self.db.open_positions(self.mode)

    def get_equity(self) -> EquityView:
        cash = self.wallet_sol()
        pv = sum(p.market_value for p in self.get_positions())
        return EquityView(equity=cash + pv, cash=cash, positions_value=pv, currency=self.currency)

    # -- swaps -------------------------------------------------------------
    def _swap(self, input_mint: str, output_mint: str, amount: int) -> tuple[dict | None, JupiterOrder | None, str | None, bool]:
        """Returns (execute_result, order, error, rejected_by_cap). Retries with a fresh order when it did not land."""
        cap = self.cfg.max_slippage_pct
        last_err: str | None = None
        for attempt in range(1, self.cfg.live.max_attempts + 1):
            try:
                order = self.jupiter.order(input_mint, output_mint, amount, self.owner, int(cap * 100),
                                           self.cfg.live.priority_fee_lamports)
            except SourceError as e:
                last_err = f"order failed: {e}"
                continue
            if not order.transaction:
                return None, order, f"Jupiter returned no transaction: {order.error}", False
            impact = order.price_impact_pct
            if impact is None:
                return None, order, "quote has no price impact; refusing to sign", True
            if abs(impact) > cap:
                return None, order, f"quoted price impact {abs(impact):.2f}% > cap {cap}%; not sent", True
            try:
                signed = sign_transaction(order.transaction, self.keypair)
                res = self.jupiter.execute(signed, order.request_id)
            except (SourceError, ValueError) as e:
                last_err = f"execute failed: {e}"
                continue
            sig = res.get("signature")
            if res.get("status") == "Success" and sig:
                ok, err = self.rpc.wait_confirmed(sig, self.cfg.live.confirm_timeout_s, self.cfg.live.confirm_poll_s)
                if ok:
                    self._balance_cache = None
                    return res, order, None, False
                last_err = f"signature {sig}: {err}"
                if err and err.startswith("transaction failed"):
                    return {**res, "status": "Failed"}, order, last_err, False
                # unconfirmed: do NOT resend blindly; it may still land
                return {**res, "status": "Unconfirmed"}, order, last_err, False
            code = res.get("code")
            last_err = f"execute status={res.get('status')} code={code} error={res.get('error')} sig={sig}"
            if code not in RETRYABLE_EXECUTE_CODES:
                return res, order, last_err, False
            log.warning("live swap attempt %d did not land (%s); re-quoting", attempt, last_err)
            self._sleep(1)
        return None, None, last_err or "swap failed", False

    def open(self, intent: TradeIntent) -> Fill:
        c = intent.candidate
        lamports = int(intent.size_quote * LAMPORTS_PER_SOL)
        fill = Fill(ok=False, side="buy", mint=c.mint, ref_price=intent.ref_price, notional=intent.size_quote)
        if lamports <= 0:
            fill.error = "size rounds to zero lamports"
            return fill
        res, order, err, rejected = self._swap(SOL_MINT, c.mint, lamports)
        if order is not None and order.price_impact_pct is not None:
            fill.slippage_pct = abs(order.price_impact_pct)
        if res:
            fill.signature = res.get("signature")
        if err or not res:
            fill.error = err
            fill.extra["rejected"] = rejected
            return fill
        sol_in = int(res.get("totalInputAmount") or order.in_amount) / LAMPORTS_PER_SOL
        try:
            decimals = self.rpc.get_mint_decimals(c.mint)
        except SourceError as e:
            # the swap landed; record it with a clear error so the owner can reconcile
            fill.error = f"swap confirmed (sig {fill.signature}) but mint decimals unavailable: {e}"
            return fill
        tokens = int(res.get("totalOutputAmount") or order.out_amount) / (10**decimals)
        if tokens <= 0:
            fill.error = "swap confirmed but no tokens received"
            return fill
        fees_sol = (int(order.raw.get("prioritizationFeeLamports") or 0)
                    + int(order.raw.get("signatureFeeLamports") or 0)) / LAMPORTS_PER_SOL
        fill_price = sol_in / tokens
        cost = sol_in + fees_sol
        pid = self.db.insert_position(self.mode, intent.trade_id or 0, c.mint, c.symbol, c.pair, tokens, fill_price,
                                      cost, c.liquidity_usd)
        fill.ok = True
        fill.fill_price = fill_price
        fill.qty = tokens
        fill.notional = sol_in
        fill.fee = fees_sol
        fill.position_id = pid
        fill.extra.update(decimals=decimals, router=order.raw.get("router"))
        if intent.ref_price > 0:
            fill.slippage_pct = max(fill.slippage_pct, (fill_price / intent.ref_price - 1) * 100)
        return fill

    def close(self, position_id: int, reason: str) -> Fill:
        pos = next((p for p in self.get_positions() if p.id == position_id), None)
        if pos is None:
            return Fill(ok=False, side="sell", mint="", error=f"position {position_id} not open")
        fill = Fill(ok=False, side="sell", mint=pos.mint, ref_price=pos.last_price, qty=pos.qty, position_id=pos.id)
        try:
            raw, decimals = self.rpc.get_token_balance(self.owner, pos.mint)
        except SourceError as e:
            fill.error = f"cannot read token balance: {e}"
            return fill
        if raw <= 0:
            fill.error = "wallet holds none of this token; needs manual review"
            return fill
        res, order, err, rejected = self._swap(pos.mint, SOL_MINT, raw)
        if order is not None and order.price_impact_pct is not None:
            fill.slippage_pct = abs(order.price_impact_pct)
        if res:
            fill.signature = res.get("signature")
        if err or not res:
            fill.error = err
            fill.extra["rejected"] = rejected
            return fill
        sol_out = int(res.get("totalOutputAmount") or order.out_amount) / LAMPORTS_PER_SOL
        fees_sol = (int(order.raw.get("prioritizationFeeLamports") or 0)
                    + int(order.raw.get("signatureFeeLamports") or 0)) / LAMPORTS_PER_SOL
        tokens = raw / (10**decimals)
        proceeds = sol_out - fees_sol
        pnl = proceeds - pos.cost
        fill_price = sol_out / tokens if tokens else 0.0
        self.db.close_position(pos.id, fill_price, proceeds, pnl, reason)
        fill.ok = True
        fill.qty = tokens
        fill.fill_price = fill_price
        fill.notional = sol_out
        fill.fee = fees_sol
        fill.extra.update(proceeds=proceeds, pnl=pnl, trade_id=pos.trade_id)
        return fill
