"""Small orchestrator that walks the pipeline in a fixed order. No LLM anywhere in the decision path.

scan_once():   Scanner -> Rug Check -> Sizer -> Executor.open -> Logger
manage_once(): price feed -> Executor.mark_to_market -> kill switch -> exits -> Executor.close -> Logger
"""

from __future__ import annotations

import logging
from typing import Protocol

from .agents.rugcheck import RugCheckAgent
from .agents.sizer import Sizer
from .alerts import Notifier
from .config import RiskConfig
from .db import Database
from .executors.base import Executor
from .http import SourceError
from .models import CloseReason, Quote, TradeIntent
from .risk import KillSwitch, evaluate_exit
from .scanner.scanner import Scanner
from .trade_logger import TradeLogger

log = logging.getLogger(__name__)


class PriceFeed(Protocol):
    def quotes(self, mints: list[str]) -> dict[str, Quote]: ...


class Orchestrator:
    def __init__(
        self,
        db: Database,
        cfg: RiskConfig,
        scanner: Scanner,
        rug: RugCheckAgent,
        sizer: Sizer,
        executor: Executor,
        price_feed: PriceFeed,
        logger: TradeLogger,
        kill_switch: KillSwitch,
        notifier: Notifier,
    ):
        self.db, self.cfg, self.scanner, self.rug, self.sizer = db, cfg, scanner, rug, sizer
        self.executor, self.price_feed, self.logger = executor, price_feed, logger
        self.kill_switch, self.notifier = kill_switch, notifier

    @property
    def live(self) -> bool:
        return self.executor.mode == "live"

    # -- entries ---------------------------------------------------------
    def scan_once(self) -> None:
        if self.kill_switch.active:
            self.logger.info("orchestrator", "skip", "kill switch active: scan skipped, no new positions")
            return
        res = self.scanner.scan()
        for name, err in res.source_errors.items():
            self.logger.error("scanner", f"source {name} unavailable, skipped this round: {err}")
        self.logger.info("scanner", "scan", f"{len(res.candidates)} candidates, {len(res.filtered)} filtered out",
                         {"filtered": [(c.symbol, why) for c, why in res.filtered[:30]]})
        for c in res.candidates:
            if self.kill_switch.active:
                break
            self._process_candidate(c)

    def _process_candidate(self, c) -> None:
        trade_id = self.logger.candidate(c)
        try:
            verdict = self.rug.check(c)
        except SourceError as e:
            # no report -> no trade
            self.logger.failed(trade_id, "rug_check", c, f"RugCheck unavailable, not trading without a report: {e}")
            return
        self.logger.rug_result(trade_id, c, verdict.passed, verdict.reasons, verdict.facts)
        if not verdict.passed:
            return
        eq = self.executor.get_equity()
        decision = self.sizer.size(eq.equity, eq.cash, len(self.executor.get_positions()), self.kill_switch.active)
        self.logger.size_result(trade_id, c, decision.ok, decision.size_quote, decision.reason)
        if not decision.ok:
            return
        ref = self.executor.price_of(c)
        fill = self.executor.open(TradeIntent(candidate=c, size_quote=decision.size_quote, ref_price=ref,
                                              reason=decision.reason, trade_id=trade_id))
        equity_after = self.executor.get_equity().equity
        if fill.ok:
            text = self.logger.opened(trade_id, c, fill, decision.size_quote, equity_after)
            if self.live:
                self.notifier.send("live_fill", text)
        else:
            self.logger.open_refused(trade_id, c, fill, equity_after)
            if self.live and not fill.extra.get("rejected"):
                self.notifier.send("live_order_failed", f"{c.symbol}: {fill.error}")

    # -- position management ---------------------------------------------
    def manage_once(self) -> None:
        positions = self.executor.get_positions()
        if positions:
            try:
                quotes = self.price_feed.quotes([p.mint for p in positions])
            except SourceError as e:
                self.logger.error("executor", f"price feed unavailable, positions not marked this round: {e}")
                quotes = None
            if quotes is not None:
                missing = [p.symbol for p in positions if p.mint not in quotes]
                if missing:
                    self.logger.error("executor", f"no price for {missing}; keeping last mark")
                self.executor.mark_to_market(quotes)

        eq = self.executor.get_equity()
        self.db.snapshot_equity(self.executor.mode, eq.equity, eq.cash, eq.positions_value)

        if self.kill_switch.update(eq.equity):
            st = self.kill_switch.state or {}
            msg = (f"daily loss {st.get('drop_pct')}% >= {self.cfg.daily_loss_kill_switch_pct}% "
                   f"(day start {st.get('day_start_equity'):.4f} -> {eq.equity:.4f} {eq.currency}). "
                   "No new positions until the owner resets it on the VPS.")
            self.logger.error("kill_switch", msg)
            self.notifier.send("kill_switch", msg)

        force = self.kill_switch.active and self.cfg.kill_switch_close_positions
        closed_any = False
        for pos in self.executor.get_positions():
            reason = CloseReason.KILL_SWITCH if force else evaluate_exit(pos, self.cfg)
            if reason is None:
                continue
            closed_any |= self.close_position(pos.id, str(reason))
        if closed_any:  # realised fees/slippage show up in the equity curve immediately
            eq = self.executor.get_equity()
            self.db.snapshot_equity(self.executor.mode, eq.equity, eq.cash, eq.positions_value)

    def close_position(self, position_id: int, reason: str) -> bool:
        pos = next((p for p in self.executor.get_positions() if p.id == position_id), None)
        if pos is None:
            return False
        fill = self.executor.close(pos.id, reason)
        equity_after = self.executor.get_equity().equity
        if fill.ok:
            text = self.logger.closed(pos.trade_id, pos.symbol, pos.entry_price, fill, reason, equity_after)
            if self.live:
                self.notifier.send("live_exit", text)
            return True
        self.logger.close_refused(pos.trade_id, pos.symbol, fill, reason, equity_after)
        if self.live and not fill.extra.get("rejected"):
            self.notifier.send("live_exit_failed", f"{pos.symbol} ({reason}): {fill.error}")
        return False
