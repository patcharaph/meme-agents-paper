"""Small orchestrator that walks the pipeline in a fixed order. No LLM anywhere in the decision path.

scan_once():   Scanner -> entry gate (meme coins: Rug Check) -> Sizer -> Executor.open -> Logger
manage_once(): price feed -> Executor.mark_to_market -> kill switch -> exits -> Executor.close -> Logger
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Protocol

from .agents.sizer import Sizer
from .alerts import Notifier
from .config import RiskConfig
from .db import Database
from .executors.base import Executor
from .http import SourceError
from .markets.base import EntryGate, MarketAdapter
from .models import CloseReason, Quote, TradeIntent, utcnow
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
        gate: EntryGate,
        sizer: Sizer,
        executor: Executor,
        price_feed: PriceFeed,
        logger: TradeLogger,
        kill_switch: KillSwitch,
        notifier: Notifier,
        market: MarketAdapter | None = None,
    ):
        self.db, self.cfg, self.scanner, self.gate, self.sizer = db, cfg, scanner, gate, sizer
        self.market = market
        self.shadows: list = []  # shadow.ShadowBook: paper A/B books fed by this loop (set by build_runtime)
        self.books: list = []  # books.MarketBook: paper books for other asset classes (set by build_runtime)
        self.executor, self.price_feed, self.logger = executor, price_feed, logger
        self.kill_switch, self.notifier = kill_switch, notifier
        self.exit_only = False  # set when live restarts with the wallet over its cap: manage exits, never buy

    @property
    def rug(self) -> EntryGate:
        """Back-compat name: for the meme_solana market the entry gate is the Rug Check agent."""
        return self.gate

    def _pending(self) -> list[dict]:
        fn = getattr(self.executor, "pending_positions", None)
        return fn() if fn else []

    def held_mints(self) -> set[str]:
        return {p.mint for p in self.executor.get_positions()} | {r["mint"] for r in self._pending()}

    @property
    def live(self) -> bool:
        return self.executor.mode == "live"

    # -- entries ---------------------------------------------------------
    def scan_once(self) -> None:
        blocked = None
        if self.kill_switch.active:
            blocked = "kill switch active: scan skipped, no new positions"
        elif self.exit_only:
            blocked = "exit-only mode (wallet over cap): scan skipped"
        elif self.market is not None and not self.market.is_open():
            self.logger.info("orchestrator", "skip", f"market {self.market.name} closed: scan skipped")
            return  # shadows follow market hours too
        if blocked:
            self.logger.info("orchestrator", "skip", blocked)
            if not self.shadows:
                return
            self._shadow_scan(self.scanner.scan(), {})  # the main bot is halted; shadow books keep trading paper
            return
        res = self.scanner.scan()
        for name, err in res.source_errors.items():
            self.logger.error("scanner", f"source {name} unavailable, skipped this round: {err}")
        self.logger.info("scanner", "scan", f"{len(res.candidates)} candidates, {len(res.filtered)} filtered out",
                         {"filtered": [(c.symbol, why) for c, why in res.filtered[:30]]})
        verdicts: dict = {}
        for c in res.candidates:
            if self.kill_switch.active or self.exit_only:
                break
            v = self._process_candidate(c)
            if v is not None:
                verdicts[c.mint] = v
        self._shadow_scan(res, verdicts)

    def _shadow_scan(self, res, verdicts: dict) -> None:
        """Offer every scanned candidate to each shadow book; reuse the main Rug Check verdicts, fetch the rest."""
        if not self.shadows:
            return
        now = utcnow()
        pool = list(res.candidates) + [c for c, _ in res.filtered]
        for book in self.shadows:
            taken = 0
            for c in pool:
                if taken >= book.cfg.scanner.max_candidates_per_scan:
                    break
                try:
                    if not book.wants(c, now):
                        continue
                    if c.mint not in verdicts:
                        verdicts[c.mint] = self.gate.check(c)
                    book.enter(c, verdicts[c.mint])
                    taken += 1
                except SourceError as e:  # no report -> no trade, also for shadows
                    log.info("shadow %s skipped %s: %s", book.name, c.symbol, e)
                except Exception:  # noqa: BLE001 - a shadow must never break the main bot
                    log.exception("shadow %s failed on %s", book.name, c.symbol)

    def _process_candidate(self, c):
        """Runs the main pipeline for one candidate; returns the entry-gate verdict when one was obtained."""
        trade_id = self.logger.candidate(c)
        try:
            verdict = self.gate.check(c)
        except SourceError as e:
            # no report -> no trade
            self.logger.failed(trade_id, "rug_check", c, f"RugCheck unavailable, not trading without a report: {e}")
            return None
        self.logger.rug_result(trade_id, c, verdict.passed, verdict.reasons, verdict.facts)
        if not verdict.passed:
            return verdict
        eq = self.executor.get_equity()
        n_open = len(self.executor.get_positions()) + len(self._pending())
        decision = self.sizer.size(eq.equity, eq.cash, n_open, self.kill_switch.active or self.exit_only)
        self.logger.size_result(trade_id, c, decision.ok, decision.size_quote, decision.reason)
        if not decision.ok:
            return verdict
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
            if self.live and fill.extra.get("pending"):
                self.notifier.send("live_order_pending", f"{c.symbol}: {fill.error}")
            elif self.live and not fill.extra.get("rejected"):
                self.notifier.send("live_order_failed", f"{c.symbol}: {fill.error}")
        return verdict

    # -- position management ---------------------------------------------
    def manage_once(self) -> None:
        reconcile = getattr(self.executor, "reconcile", None)
        if reconcile:
            for ev in reconcile():
                self.logger.reconciled(ev.trade_id, ev.symbol, ev.kind, ev.message, ev.data)
                # each event is a one-time state change; tokens vanishing is never routine
                kind = "critical_balance_zero" if ev.kind == "balance_zero" else f"live_{ev.kind}"
                self.notifier.send(kind, ev.message)
        positions = self.executor.get_positions()
        watched = self._watched()
        shadow_mints = [m for b in self.shadows for m in b.mints()]
        quotes = None
        if positions or watched or shadow_mints:
            mints = list(dict.fromkeys([p.mint for p in positions] + [w["mint"] for w in watched] + shadow_mints))
            try:
                quotes = self.price_feed.quotes(mints)
            except SourceError as e:
                if positions:
                    self.logger.error("executor", f"price feed unavailable, positions not marked this round: {e}")
                quotes = None
            if quotes is not None:
                missing = [p.symbol for p in positions if p.mint not in quotes]
                if missing:
                    self.logger.error("executor", f"no price for {missing}; keeping last mark")
                if positions:
                    self.executor.mark_to_market(quotes)
                self._record_ticks(positions, watched, quotes)
        for book in self.shadows:
            try:
                book.manage(quotes)
            except Exception:  # noqa: BLE001 - a shadow must never break the main bot
                log.exception("shadow %s manage failed", book.name)

        eq = self.executor.get_equity()
        self.db.snapshot_equity(self.executor.mode, eq.equity, eq.cash, eq.positions_value)

        if self.kill_switch.update(eq.equity):
            st = self.kill_switch.state or {}
            if st.get("type") == "total":
                msg = (f"total loss {st.get('drop_pct')}% >= {self.cfg.total_loss_kill_switch_pct}% of starting "
                       f"equity ({st.get('starting_equity'):.4f} -> {eq.equity:.4f} {eq.currency}). Trading halted.")
            else:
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

    def tick_books(self) -> None:
        """Run each market book once (they throttle themselves). Called from the books thread, never from the
        main loop, so a slow market-data API can never delay the main bot's exits."""
        for mb in self.books:
            try:
                mb.tick()
            except SourceError as e:
                log.info("book %s skipped a round: %s", mb.name, e)
            except Exception:  # noqa: BLE001 - a book must never break the main bot
                log.exception("book %s failed", mb.name)

    # -- price ticks for replay ----------------------------------------------
    def _watched(self) -> list[dict]:
        mins = self.cfg.watch_after_close_minutes
        if not mins:
            return []
        return self.db.watched_closed_positions(self.executor.mode, utcnow() - timedelta(minutes=mins))

    def _record_ticks(self, positions, watched: list[dict], quotes: dict[str, Quote]) -> None:
        """Data only: a failure here must never affect trading."""
        qp = getattr(self.executor, "quote_price", None)
        if qp is None:
            return
        try:
            rows = [(p.id, qp(quotes[p.mint]), quotes[p.mint].liquidity_usd) for p in positions if p.mint in quotes]
            rows += [(w["id"], qp(quotes[w["mint"]]), quotes[w["mint"]].liquidity_usd) for w in watched
                     if w["mint"] in quotes]
            self.db.add_ticks([r for r in rows if r[1] > 0])
        except Exception:  # noqa: BLE001
            log.exception("could not record price ticks")

    def close_position(self, position_id: int, reason: str) -> bool:
        pos = next((p for p in self.executor.get_positions() if p.id == position_id), None)
        if pos is None:
            return False
        fill = self.executor.close(pos.id, reason)
        equity_after = self.executor.get_equity().equity
        if fill.ok:
            if fill.extra.get("balance_zero"):
                reason = f"{reason}:balance_zero"
            text = self.logger.closed(pos.trade_id, pos.symbol, pos.entry_price, fill, reason, equity_after)
            self.db.execute("DELETE FROM kv WHERE key=?", (f"exit_fail:{pos.id}",))
            if fill.extra.get("balance_zero"):
                self.notifier.send("critical_balance_zero", f"{pos.symbol}: wallet held 0 tokens at exit; position "
                                   "closed with proceeds unknown (booked as 0). Check the wallet history.")
            elif self.live:
                self.notifier.send("live_exit", text)
            return True
        self.logger.close_refused(pos.trade_id, pos.symbol, fill, reason, equity_after)
        if fill.extra.get("pending"):
            self.notifier.send("live_exit_pending", f"{pos.symbol} ({reason}): {fill.error}")
            return False
        self._exit_failure_alert(pos.id, pos.symbol, reason, fill.error or "unknown error",
                                 bool(fill.extra.get("rejected")))
        return False

    def _exit_failure_alert(self, position_id: int, symbol: str, reason: str, error: str, rejected: bool,
                            now: datetime | None = None) -> None:
        """Every refused/failed exit is alerted (rejected ones too), at most once per interval per position;
        the Nth consecutive failure escalates to a critical alert immediately."""
        now = now or utcnow()
        key = f"exit_fail:{position_id}"
        st = self.db.get(key) or {"count": 0, "last_alert": None}
        st["count"] += 1
        n, critical_at = st["count"], self.cfg.exit_critical_failures
        last = datetime.fromisoformat(st["last_alert"]) if st["last_alert"] else None
        due = last is None or now - last >= timedelta(minutes=self.cfg.exit_alert_interval_minutes)
        kind = "exit_failed_critical" if n >= critical_at else "exit_failed"
        if due or n == critical_at:
            what = "refused" if rejected else "failed"
            self.notifier.send(kind, f"{symbol} exit ({reason}) {what} {n}x in a row: {error}")
            st["last_alert"] = now.isoformat()
        self.db.set(key, st)
