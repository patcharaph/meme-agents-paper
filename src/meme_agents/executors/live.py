"""LiveExecutor: real swaps on Solana through Jupiter Swap API v2, quoted in SOL.

Same interface as PaperExecutor. Invariants (see SPEC.md "LiveExecutor"):

- Never re-quote/re-sign while the previous signature could still land. The signature is computed from the signed
  transaction before sending; after any timeout/error/"did not land" answer we poll that signature on our own RPC
  until it confirms, fails, or its blockhash provably expires. Only an expired signature allows a new order.
- A transaction that was sent but whose outcome is still unknown becomes a *pending* position carrying its
  signature; `reconcile()` resolves it every tick from the signature status and the real wallet token balance.
- Entries use `max_slippage_pct`; exits use `max_exit_slippage_pct` (a stop loss that cannot fill is worse).
- No deposit/top-up code exists anywhere in this project.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable

from solders.keypair import Keypair

from ..config import RiskConfig
from ..db import Database
from ..http import SourceError
from ..models import Candidate, Fill, Position, Quote, TradeIntent, utcnow
from ..scanner.dexscreener import SOL_MINT
from .base import EquityView
from .jupiter import RETRYABLE_EXECUTE_CODES, JupiterClient, JupiterOrder, sign_transaction, transaction_signature
from .solana_rpc import LAMPORTS_PER_SOL, SolanaRpc
from .token_accounts import SIGNATURE_FEE_LAMPORTS, TOKEN_PROGRAMS, build_close_tx

log = logging.getLogger(__name__)

CONFIRMED = ("confirmed", "finalized")


@dataclass
class SwapOutcome:
    status: str  # confirmed | rejected (never sent) | failed (did not land / reverted) | pending (unknown)
    order: JupiterOrder | None = None
    signature: str | None = None
    result: dict | None = None  # /execute response, when we got one
    error: str | None = None


@dataclass
class ReconcileEvent:
    kind: str  # reconciled_open | reconciled_void | reconciled_close | reconciled_reopen | balance_zero
    position_id: int
    trade_id: int
    symbol: str
    message: str
    data: dict = field(default_factory=dict)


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
        cap_sol: float | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.db, self.cfg, self.keypair, self.rpc, self.jupiter = db, cfg, keypair, rpc, jupiter
        self.owner = str(keypair.pubkey())
        self.cap_sol = cap_sol  # from the start gate (LiveLimits.cap_sol); None = refuse every buy
        self._sol_usd_fn = sol_usd
        self._sol_usd: float | None = None
        self._sleep = sleep
        self._clock = clock
        self._balance_cache: tuple[float, float] | None = None  # (clock ts, SOL)

    # -- prices ------------------------------------------------------------
    def sol_usd(self) -> float:
        if self._sol_usd is None:
            self._sol_usd = self._sol_usd_fn()
        return self._sol_usd

    def price_of(self, c: Candidate) -> float:
        return c.price_usd / self.sol_usd()

    def quote_price(self, q: Quote) -> float:
        """A price observation in this executor's quote units (SOL per token)."""
        return q.price_usd / (self._sol_usd or self.sol_usd())

    def mark_to_market(self, quotes: dict[str, Quote]) -> None:
        self._sol_usd = self._sol_usd_fn()  # refresh once per tick
        for p in self.get_positions():
            q = quotes.get(p.mint)
            if q and q.price_usd > 0:
                px = q.price_usd / self._sol_usd
                self.db.mark_position(p.id, px, max(p.high_water, px), q.liquidity_usd)

    # -- state -------------------------------------------------------------
    def wallet_sol(self, fresh: bool = False) -> float:
        now = self._clock()
        if not fresh and self._balance_cache and now - self._balance_cache[0] < 5:
            return self._balance_cache[1]
        sol = self.rpc.get_balance_lamports(self.owner) / LAMPORTS_PER_SOL
        self._balance_cache = (now, sol)
        return sol

    def get_positions(self) -> list[Position]:
        return self.db.open_positions(self.mode)

    def pending_positions(self) -> list[dict]:
        return self.db.pending_positions(self.mode)

    def get_equity(self) -> EquityView:
        cash = self.wallet_sol()
        pv = sum(p.market_value for p in self.get_positions())
        for r in self.pending_positions():  # SOL already left the wallet for pending buys: count them at cost
            pv += r["cost"] if r["status"] == "pending_open" else r["qty"] * r["last_price"]
        return EquityView(equity=cash + pv, cash=cash, positions_value=pv, currency=self.currency)

    # -- signature tracking ------------------------------------------------
    def _status(self, signature: str) -> tuple[str, str | None]:
        """('confirmed'|'failed'|'unseen', error)."""
        st = self.rpc.signature_status(signature)
        if not st:
            return "unseen", None
        if st.get("err"):
            return "failed", f"transaction failed on-chain: {st['err']}"
        if st.get("confirmationStatus") in CONFIRMED:
            return "confirmed", None
        return "unseen", None  # processed only: keep waiting

    def _await_signature(self, signature: str, order: JupiterOrder,
                         deadline: float | None = None) -> tuple[str, str | None]:
        """Poll until confirmed / failed / provably expired. Returns (state, error); state 'unknown' if RPC
        never answered. 'expired' is the ONLY state that allows sending a new order."""
        lv = self.cfg.live
        lvbh = order.last_valid_block_height
        start = self._clock()
        hard_deadline = start + lv.blockhash_expiry_s + max(lv.confirm_timeout_s, 30)
        if deadline is not None:
            hard_deadline = min(hard_deadline, deadline)
        answered = False
        while True:
            try:
                state, err = self._status(signature)
                answered = True
                if state != "unseen":
                    return state, err
                if lvbh is not None:
                    if self.rpc.get_block_height() > lvbh:
                        state, err = self._status(signature)  # final check: it may have landed at the edge
                        return ("expired", None) if state == "unseen" else (state, err)
                elif self._clock() - start >= lv.blockhash_expiry_s:
                    state, err = self._status(signature)
                    return ("expired", None) if state == "unseen" else (state, err)
            except SourceError as e:
                log.warning("signature %s status unavailable: %s", signature, e)
            if self._clock() >= hard_deadline:
                return "unknown", "signature outcome unknown (RPC unavailable or blockhash not yet expired)" \
                    if answered else "signature outcome unknown (RPC unavailable)"
            self._sleep(lv.confirm_poll_s)

    # -- swaps -------------------------------------------------------------
    def _priority(self, exit_: bool) -> tuple[int, bool]:
        """(priorityFeeLamports, max_cap): an exact fee from config, else a cap on Jupiter's estimate."""
        lv = self.cfg.live
        if lv.priority_fee_lamports is not None:
            return lv.priority_fee_lamports, False
        return (lv.max_priority_fee_lamports_exit if exit_ else lv.max_priority_fee_lamports_entry), True

    def _swap(self, input_mint: str, output_mint: str, amount: int, cap_pct: float,
              landed_check: Callable[[], bool] | None = None, exit_: bool = False) -> SwapOutcome:
        """landed_check: wallet-balance test run before any re-quote. If the balance moved, an earlier attempt
        landed even though its signature was never seen -> pending, never a second swap."""
        lv = self.cfg.live
        last_err: str | None = None
        deadline = self._clock() + lv.max_swap_seconds
        for attempt in range(1, lv.max_attempts + 1):
            if attempt > 1 and self._clock() >= deadline:
                return SwapOutcome("failed", None, None, None,
                                   f"swap time budget {lv.max_swap_seconds:.0f}s exhausted; {last_err}")
            try:
                fee, max_cap = self._priority(exit_)
                order = self.jupiter.order(input_mint, output_mint, amount, self.owner, int(cap_pct * 100),
                                           fee, max_cap=max_cap)
            except SourceError as e:  # nothing was signed or sent: safe to try again
                last_err = f"order failed: {e}"
                self._sleep(1)
                continue
            problems = order.validation_problems(amount, self.owner)
            if problems:
                return SwapOutcome("rejected", order, error="invalid order: " + "; ".join(problems))
            if order.priority_fee_lamports > fee:
                return SwapOutcome("rejected", order, error=f"priority fee {order.priority_fee_lamports} lamports > "
                                   f"cap {fee}; not signed")
            impact = order.price_impact_pct
            if impact is None:
                return SwapOutcome("rejected", order, error="quote has no price impact; refusing to sign")
            if abs(impact) > cap_pct:
                return SwapOutcome("rejected", order,
                                   error=f"quoted price impact {abs(impact):.2f}% > cap {cap_pct}%; not sent")
            try:
                signed = sign_transaction(order.transaction, self.keypair)
            except ValueError as e:
                return SwapOutcome("rejected", order, error=f"cannot sign: {e}")
            sig = transaction_signature(signed)
            if lv.simulate_before_send:
                try:
                    sim_err = self.rpc.simulate(signed)
                except SourceError as e:
                    return SwapOutcome("rejected", order, sig, error=f"simulation unavailable, not sent: {e}")
                if sim_err:
                    return SwapOutcome("rejected", order, sig, error=f"simulation failed, not sent: {sim_err}")

            res: dict | None = None
            try:
                res = self.jupiter.execute(signed, order.request_id)
            except SourceError as e:
                last_err = f"execute error: {e}"
            code = (res or {}).get("code")
            if res is not None:
                last_err = (f"execute status={res.get('status')} code={code} error={res.get('error')}"
                            if res.get("status") != "Success" else None)

            if res is not None and res.get("status") != "Success" and code not in RETRYABLE_EXECUTE_CODES:
                # explicit, non-retryable rejection: one status check, never re-sent
                try:
                    state, err = self._status(sig)
                except SourceError:
                    state, err = "unseen", None
                if state == "confirmed":
                    return SwapOutcome("confirmed", order, sig, res)
                return SwapOutcome("failed", order, sig, res, err or last_err)

            state, err = self._await_signature(sig, order, deadline)
            if state == "confirmed":
                self._balance_cache = None
                return SwapOutcome("confirmed", order, sig, res if (res or {}).get("status") == "Success" else None)
            if state == "failed":
                return SwapOutcome("failed", order, sig, res, err)
            if state == "unknown":
                return SwapOutcome("pending", order, sig, res, err)
            # expired: never seen on our RPC. Before any re-quote, check the wallet itself.
            if landed_check is not None:
                try:
                    moved = landed_check()
                except SourceError as e:
                    return SwapOutcome("pending", order, sig, res, f"signature {sig} unseen and balance unreadable "
                                       f"({e}); not re-sending")
                if moved:
                    return SwapOutcome("pending", order, sig, res, f"signature {sig} unseen but wallet balance "
                                       "changed: treating as landed, reconciling")
            last_err = f"signature {sig} expired without landing ({last_err or 'no confirmation'})"
            log.warning("live swap attempt %d expired; re-quoting", attempt)
        return SwapOutcome("failed", None, None, None, last_err or "swap failed")

    # -- orders ------------------------------------------------------------
    def open(self, intent: TradeIntent) -> Fill:
        c = intent.candidate
        lamports = int(intent.size_quote * LAMPORTS_PER_SOL)
        fill = Fill(ok=False, side="buy", mint=c.mint, ref_price=intent.ref_price, notional=intent.size_quote)

        def refuse(msg: str, rejected: bool = True) -> Fill:
            fill.error = msg
            fill.extra["rejected"] = rejected
            return fill

        if lamports <= 0:
            return refuse("size rounds to zero lamports")
        if self.cap_sol is None:
            return refuse("no wallet cap from the start gate; refusing to buy")
        per_trade_cap = self.cap_sol * (self.cfg.live.max_position_pct or 0) / 100
        if intent.size_quote > per_trade_cap + 1e-12:
            return refuse(f"size {intent.size_quote:.6f} SOL > per-trade cap {per_trade_cap:.6f} SOL")
        try:
            bal = self.wallet_sol(fresh=True)
            decimals = self.rpc.get_mint_decimals(c.mint)
            pre_tok, _ = self.rpc.get_token_balance(self.owner, c.mint)
        except SourceError as e:
            return refuse(f"pre-trade reads failed, not buying: {e}", rejected=False)
        limit = self.cap_sol * (1 + self.cfg.live.max_wallet_overshoot_pct / 100)
        if bal > limit:
            return refuse(f"wallet {bal:.6f} SOL > cap {self.cap_sol:.6f} SOL (+{self.cfg.live.max_wallet_overshoot_pct}%)"
                          "; no new buys")

        out = self._swap(SOL_MINT, c.mint, lamports, self.cfg.max_slippage_pct,
                         landed_check=lambda: self.rpc.get_token_balance(self.owner, c.mint)[0] > pre_tok)
        fill.signature = out.signature
        if out.order is not None and out.order.price_impact_pct is not None:
            fill.slippage_pct = abs(out.order.price_impact_pct)
        if out.status in ("rejected", "failed"):
            return refuse(out.error or out.status, rejected=out.status == "rejected")
        if out.status == "pending":
            pid = self.db.insert_position(self.mode, intent.trade_id or 0, c.mint, c.symbol, c.pair, 0.0, 0.0,
                                          intent.size_quote, c.liquidity_usd, status="pending_open",
                                          pending_signature=out.signature, pending_reason="open")
            fill.position_id = pid
            fill.extra["pending"] = True
            return refuse(f"buy sent (sig {out.signature}) but outcome unknown; reconciling every tick", False)

        # confirmed: account from real wallet deltas, fall back to Jupiter's numbers
        tokens, cost, notional = self._buy_amounts(out, c.mint, pre_tok, bal, decimals, lamports)
        if tokens <= 0:
            pid = self.db.insert_position(self.mode, intent.trade_id or 0, c.mint, c.symbol, c.pair, 0.0, 0.0,
                                          cost, c.liquidity_usd, status="pending_open",
                                          pending_signature=out.signature, pending_reason="open")
            fill.position_id = pid
            fill.extra["pending"] = True
            return refuse(f"buy confirmed (sig {out.signature}) but token balance not visible yet; reconciling",
                          False)
        fill_price = notional / tokens
        pid = self.db.insert_position(self.mode, intent.trade_id or 0, c.mint, c.symbol, c.pair, tokens, fill_price,
                                      cost, c.liquidity_usd)
        fill.ok = True
        fill.fill_price = fill_price
        fill.qty = tokens
        fill.notional = notional
        fill.fee = max(cost - notional, 0.0)
        fill.position_id = pid
        fill.extra.update(decimals=decimals, router=out.order.raw.get("router") if out.order else None)
        if intent.ref_price > 0:
            fill.slippage_pct = max(fill.slippage_pct, (fill_price / intent.ref_price - 1) * 100)
        return fill

    def _buy_amounts(self, out: SwapOutcome, mint: str, pre_tok: int, pre_sol: float, decimals: int,
                     lamports: int) -> tuple[float, float, float]:
        """(tokens, all-in SOL cost incl. fees+rent, SOL that went into the route)."""
        res, order = out.result or {}, out.order
        notional = int(res.get("totalInputAmount") or lamports) / LAMPORTS_PER_SOL
        fallback_cost = notional + (order.fee_lamports if order else 0) / LAMPORTS_PER_SOL
        try:
            post_tok, _ = self.rpc.get_token_balance(self.owner, mint)
            post_sol = self.wallet_sol(fresh=True)
            tokens = (post_tok - pre_tok) / (10**decimals)
            cost = pre_sol - post_sol
            if cost <= 0:
                cost = fallback_cost
        except SourceError:
            raw_out = int(res.get("totalOutputAmount") or 0)
            tokens, cost = raw_out / (10**decimals), fallback_cost
        return tokens, cost, min(notional, cost)

    def close(self, position_id: int, reason: str) -> Fill:
        pos = next((p for p in self.get_positions() if p.id == position_id), None)
        if pos is None:
            return Fill(ok=False, side="sell", mint="", error=f"position {position_id} not open")
        fill = Fill(ok=False, side="sell", mint=pos.mint, ref_price=pos.last_price, qty=pos.qty, position_id=pos.id)
        try:
            raw, decimals = self.rpc.get_token_balance(self.owner, pos.mint)
            pre_sol = self.wallet_sol(fresh=True)
        except SourceError as e:
            fill.error = f"cannot read balances: {e}"
            return fill
        if raw <= 0:
            try:  # one empty read can be a lagging RPC node; never drop a live position on a single read
                self._sleep(self.cfg.live.confirm_poll_s)
                raw, decimals = self.rpc.get_token_balance(self.owner, pos.mint)
            except SourceError as e:
                fill.error = f"cannot re-read token balance: {e}"
                return fill
            if raw <= 0:
                return self._close_zero_balance(pos, reason, fill)

        out = self._swap(pos.mint, SOL_MINT, raw, self.cfg.max_exit_slippage_pct,
                         landed_check=lambda: self.rpc.get_token_balance(self.owner, pos.mint)[0] < raw, exit_=True)
        fill.signature = out.signature
        if out.order is not None and out.order.price_impact_pct is not None:
            fill.slippage_pct = abs(out.order.price_impact_pct)
        if out.status in ("rejected", "failed"):
            fill.error = out.error or out.status
            fill.extra["rejected"] = out.status == "rejected"
            return fill
        if out.status == "pending":
            expected = (out.order.out_amount / LAMPORTS_PER_SOL) if out.order else None
            self.db.set_pending(pos.id, "pending_close", out.signature, reason, expected)
            fill.error = f"sell sent (sig {out.signature}) but outcome unknown; reconciling every tick"
            fill.extra["pending"] = True
            return fill

        res, order = out.result or {}, out.order
        gross = int(res.get("totalOutputAmount") or (order.out_amount if order else 0)) / LAMPORTS_PER_SOL
        fallback = gross - (order.fee_lamports if order else 0) / LAMPORTS_PER_SOL
        try:
            proceeds = self.wallet_sol(fresh=True) - pre_sol
            if proceeds <= 0 < fallback:
                proceeds = fallback
        except SourceError:
            proceeds = fallback
        tokens = raw / (10**decimals)
        pnl = proceeds - pos.cost
        fill_price = gross / tokens if tokens else 0.0
        self.db.close_position(pos.id, fill_price, proceeds, pnl, reason)
        if self.cfg.live.close_token_accounts:  # whole balance sold: reclaim the account rent on a later tick
            self.db.set(f"ata_close:{pos.id}", {"mint": pos.mint, "symbol": pos.symbol, "state": "todo",
                                                "attempts": 0})
        fill.ok = True
        fill.qty = tokens
        fill.fill_price = fill_price
        fill.notional = gross
        fill.fee = max(gross - proceeds, 0.0)
        fill.extra.update(proceeds=proceeds, pnl=pnl, trade_id=pos.trade_id)
        return fill

    def _close_zero_balance(self, pos: Position, reason: str, fill: Fill) -> Fill:
        """The wallet no longer holds the token (e.g. an earlier sell landed late). Close it once, honestly:
        proceeds unknown are booked as 0 (pessimistic) and flagged."""
        self.db.close_position(pos.id, 0.0, 0.0, -pos.cost, f"{reason}:balance_zero")
        fill.ok = True
        fill.qty = 0.0
        fill.extra.update(proceeds=0.0, pnl=-pos.cost, trade_id=pos.trade_id, balance_zero=True)
        fill.error = None
        return fill

    # -- reconciliation (every tick) ----------------------------------------
    def reconcile(self, now: datetime | None = None) -> list[ReconcileEvent]:
        events: list[ReconcileEvent] = []
        now = now or utcnow()
        grace_s = self.cfg.live.blockhash_expiry_s * 2
        for r in self.pending_positions():
            sig = r["pending_signature"]
            try:
                state, err = self._status(sig) if sig else ("unseen", None)
                age = (now - datetime.fromisoformat(r["pending_since"])).total_seconds() if r["pending_since"] else 1e9
                if state == "unseen" and age < grace_s:
                    continue  # may still land
                raw, decimals = self.rpc.get_token_balance(self.owner, r["mint"])
            except SourceError as e:
                log.warning("reconcile %s: %s", r["id"], e)
                continue
            base = dict(position_id=r["id"], trade_id=r["trade_id"], symbol=r["symbol"])
            info = {"signature": sig, "state": state, "error": err, "token_raw": raw}
            if r["status"] == "pending_open":
                if raw > 0:
                    qty = raw / (10**decimals)
                    entry = r["cost"] / qty
                    self.db.activate_position(r["id"], qty, entry)
                    events.append(ReconcileEvent("reconciled_open", message=(
                        f"pending buy {sig} resolved: holding {qty:.6g} {r['symbol']} at ~{entry:.6g} SOL (cost basis "
                        "is the size sent; exact fees unknown)"), data=info, **base))
                else:
                    self.db.void_position(r["id"], f"not_filled:{state}")
                    events.append(ReconcileEvent("reconciled_void", message=(
                        f"pending buy {sig} did not result in tokens ({state}); voided"), data=info, **base))
            else:  # pending_close
                if raw == 0:
                    proceeds = r["pending_expected"] or 0.0
                    self.db.close_position(r["id"], 0.0, proceeds, proceeds - r["cost"],
                                           r["pending_reason"] or "reconciled")
                    events.append(ReconcileEvent("reconciled_close", message=(
                        f"pending sell {sig} resolved: wallet holds 0 {r['symbol']}; closed with estimated "
                        f"proceeds {proceeds:.6g} SOL"), data=info, **base))
                else:
                    self.db.set_pending(r["id"], "open", None, None)
                    events.append(ReconcileEvent("reconciled_reopen", message=(
                        f"pending sell {sig} did not land ({state}); position open again, exit will retry"),
                        data=info, **base))
        for p in self.get_positions():  # tokens gone from the wallet without our knowledge
            try:
                raw, _ = self.rpc.get_token_balance(self.owner, p.mint)
            except SourceError:
                continue
            key = f"zero_reads:{p.id}"
            if raw > 0:
                if self.db.get(key):
                    self.db.execute("DELETE FROM kv WHERE key=?", (key,))
                continue
            n = int(self.db.get(key) or 0) + 1  # require 2 consecutive empty reads (lagging RPC nodes)
            self.db.set(key, n)
            if n >= 2:
                self.db.execute("DELETE FROM kv WHERE key=?", (key,))
                self.db.close_position(p.id, 0.0, 0.0, -p.cost, "balance_zero")
                events.append(ReconcileEvent("balance_zero", p.id, p.trade_id, p.symbol, (
                    f"wallet holds 0 {p.symbol}; position closed (proceeds unknown, booked as 0)"), {"token_raw": 0}))
        self._sweep_token_accounts()
        if events:
            self._balance_cache = None
        return events

    # -- rent reclaim ------------------------------------------------------
    def _sweep_token_accounts(self, max_attempts: int = 3) -> None:
        """Close emptied token accounts left by full sells and credit the refunded rent to that trade's PnL
        (its cost already included the rent). Never sends a swap, never touches a held token, never raises."""
        rows = self.db.query("SELECT key, value FROM kv WHERE key LIKE 'ata_close:%'")
        if not rows:
            return
        held = {p.mint for p in self.get_positions()} | {r["mint"] for r in self.pending_positions()}
        for row in rows:
            key, job = row["key"], self.db.get(row["key"])
            pid = int(key.split(":", 1)[1])
            try:
                if job["state"] == "sent":
                    state, err = self._status(job["sig"])
                    if state == "confirmed":
                        refund = (job["lamports"] - SIGNATURE_FEE_LAMPORTS) / LAMPORTS_PER_SOL
                        self.db.execute("UPDATE positions SET proceeds=proceeds+?, pnl=pnl+? WHERE id=?",
                                        (refund, refund, pid))
                        self.db.add_event("executor", "rent_refund", f"closed {job['symbol']} token account: "
                                          f"{refund:.6f} SOL rent back to the wallet and added to the trade's PnL",
                                          mint=job["mint"], data={"signature": job["sig"], "position_id": pid})
                        self.db.execute("DELETE FROM kv WHERE key=?", (key,))
                        self._balance_cache = None
                        continue
                    if state == "unseen" and self.rpc.get_block_height() <= job["lvbh"]:
                        continue  # may still land
                    job.update(state="todo", attempts=job["attempts"] + 1, last_error=err or "expired")
                if job["attempts"] >= max_attempts:
                    self.db.add_event("executor", "rent_refund_failed", f"gave up closing the {job['symbol']} "
                                      f"token account after {job['attempts']} tries ({job.get('last_error')}); "
                                      "the rent can be reclaimed by hand", mint=job["mint"])
                    self.db.execute("DELETE FROM kv WHERE key=?", (key,))
                    continue
                if job["mint"] in held:  # bought again: the account is in use
                    self.db.execute("DELETE FROM kv WHERE key=?", (key,))
                    continue
                empty = [a for a in self.rpc.token_accounts(self.owner, job["mint"])
                         if a["amount"] == 0 and a["program"] in TOKEN_PROGRAMS]
                if not empty:  # already closed, or dust left: nothing safe to do
                    self.db.execute("DELETE FROM kv WHERE key=?", (key,))
                    continue
                blockhash, lvbh = self.rpc.latest_blockhash()
                signed = build_close_tx(self.keypair, empty, blockhash)
                if self.cfg.live.simulate_before_send:
                    sim_err = self.rpc.simulate(signed)
                    if sim_err:  # e.g. Token-2022 withheld fees: account cannot close yet
                        job.update(attempts=job["attempts"] + 1, last_error=f"simulation: {sim_err}")
                        self.db.set(key, job)
                        continue
                job.update(state="sent", sig=transaction_signature(signed), lvbh=lvbh,
                           lamports=sum(a["lamports"] for a in empty))
                self.db.set(key, job)  # recorded before sending: an unknown outcome is re-checked, never re-sent blind
                self.rpc.send_transaction(signed)
            except (SourceError, KeyError, ValueError) as e:
                log.warning("token account close for position %s: %s", pid, e)
                job["attempts"] = job.get("attempts", 0) + 1
                job["last_error"] = str(e)
                self.db.set(key, job)
