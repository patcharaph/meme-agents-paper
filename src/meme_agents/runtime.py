"""Wires agents, executor and clients together, and runs the background worker loop."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import timedelta

from .agents.rugcheck import RugCheckClient
from .agents.sizer import Sizer
from .alerts import MultiNotifier, Notifier, build_notifier
from .config import RiskConfig, Settings, effective_max_position_pct, load_risk_config
from .db import Database
from .executors.base import Executor
from .executors.paper import PaperExecutor
from .http import ApiClient
from .markets.base import MarketAdapter, MarketRegistry, default_markets
from .models import utcnow
from .orchestrator import Orchestrator, PriceFeed
from .reasons import MockReasonWriter, OpenRouterReasonWriter, ReasonWriter
from .reports import build_summary, write_summary
from .risk import KillSwitch, bangkok_date
from .safety import LiveLimits, check_live_startup
from .scanner.base import SourceRegistry
from .scanner.scanner import Scanner
from .trade_logger import TradeLogger

log = logging.getLogger(__name__)


@dataclass
class Runtime:
    settings: Settings
    cfg: RiskConfig
    db: Database
    executor: Executor
    orchestrator: Orchestrator
    kill_switch: KillSwitch
    notifier: Notifier
    logger: TradeLogger
    live_limits: LiveLimits | None = None
    market: MarketAdapter | None = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None
    books_thread: threading.Thread | None = None
    heartbeat: float | None = None  # monotonic time of the last completed worker loop

    @property
    def mode(self) -> str:
        return self.executor.mode

    def starting_equity(self) -> float:
        if self.mode == "paper":
            return float(self.cfg.starting_equity)
        return float(self.db.get("live:starting_equity", self.executor.get_equity().equity))

    def summary(self) -> dict:
        return build_summary(self.db, self.mode, self.executor.get_equity(), self.kill_switch, self.starting_equity())

    def write_summary(self) -> None:
        write_summary(self.summary(), self.settings.reports_dir)
        try:  # comparison report (#25); must never stop the daily summary or trading
            from .performance import build_performance, write_performance

            write_performance(build_performance(self.db, self.mode, self.cfg.stop_loss_pct),
                              self.settings.reports_dir)
        except Exception:  # noqa: BLE001
            log.exception("could not write performance.json")

    # -- worker ----------------------------------------------------------
    def start_worker(self) -> None:
        self.thread = threading.Thread(target=self._loop, name="pipeline", daemon=True)
        self.thread.start()
        if self.orchestrator.books:
            self.books_thread = threading.Thread(target=self._books_loop, name="books", daemon=True)
            self.books_thread.start()

    def _books_loop(self) -> None:
        while not self.stop_event.is_set():
            self.orchestrator.tick_books()  # swallows its own errors
            self.stop_event.wait(5.0)

    def _loop(self) -> None:
        next_scan = next_mark = next_report = 0.0
        last_day = bangkok_date()
        last_ks = self.kill_switch.active
        while not self.stop_event.is_set():
            now = time.monotonic()
            try:
                if now >= next_mark:
                    self.orchestrator.manage_once()
                    next_mark = now + self.cfg.mark_interval_s
                if now >= next_scan:
                    self.orchestrator.scan_once()
                    next_scan = now + self.cfg.scan_interval_s
                day, ks = bangkok_date(), self.kill_switch.active
                if now >= next_report or day != last_day or ks != last_ks:
                    self.write_summary()
                    next_report = now + 600
                    last_day, last_ks = day, ks
                # only a round that completed counts: a loop that keeps throwing goes stale -> /health 503
                self.heartbeat = time.monotonic()
            except Exception as e:  # noqa: BLE001 - one bad round must not kill the bot
                log.exception("pipeline round failed")
                self.logger.error("orchestrator", f"round failed: {type(e).__name__}: {e}")
            self.stop_event.wait(1.0)

    def stop(self) -> None:
        self.stop_event.set()
        for t in (self.thread, self.books_thread):
            if t:
                t.join(timeout=30)


def make_reason_writer(settings: Settings) -> ReasonWriter:
    if settings.reason_writer == "openrouter" and settings.openrouter_api_key:
        return OpenRouterReasonWriter(settings.openrouter_api_key.get_secret_value(), settings.openrouter_model)
    return MockReasonWriter()


def build_runtime(
    settings: Settings | None = None,
    cfg: RiskConfig | None = None,
    *,
    db: Database | None = None,
    registry: SourceRegistry | None = None,
    executor: Executor | None = None,
    price_feed: PriceFeed | None = None,
    rugcheck_client: RugCheckClient | None = None,
    notifier: Notifier | None = None,
    live_balance_sol=None,
    live_sol_usd=None,
    markets: MarketRegistry | None = None,
    book_sources: dict | None = None,
) -> Runtime:
    settings = settings or Settings()
    cfg = cfg or load_risk_config(settings.config_path, settings)
    rl = cfg.rate_limits

    live_limits: LiveLimits | None = None
    # everything asset-specific (sources, price feed, entry gate, market hours) comes from the adapter
    market = (markets or default_markets()).build(
        cfg.market, cfg=cfg, registry=registry, price_feed=price_feed, rugcheck_client=rugcheck_client)
    feed = market.price_feed

    if cfg.mode == "live":
        # the gate runs BEFORE any wallet object or executor exists
        from .safety import static_live_problems, LiveStartRefused

        problems = static_live_problems(settings, cfg)
        if problems:
            raise LiveStartRefused(problems)
        if executor is None:
            from .executors.jupiter import JupiterClient, load_keypair
            from .executors.live import LiveExecutor
            from .executors.solana_rpc import LAMPORTS_PER_SOL, SolanaRpc

            keypair = load_keypair(settings.wallet_private_key.get_secret_value())
            rpc = SolanaRpc(settings.solana_rpc_url)
            live_balance_sol = live_balance_sol or (lambda: rpc.get_balance_lamports(str(keypair.pubkey())) / LAMPORTS_PER_SOL)
            live_sol_usd = live_sol_usd or feed.sol_usd
        db = db or getattr(executor, "db", None) or Database(settings.db_path)
        has_open = bool(db.query("SELECT 1 FROM positions WHERE mode='live' AND status IN "
                                 "('open','pending_open','pending_close') LIMIT 1"))
        live_limits = check_live_startup(settings, cfg, live_balance_sol, live_sol_usd, has_open_positions=has_open)
        if executor is None:
            headers = {"x-api-key": settings.jupiter_api_key.get_secret_value()} if settings.jupiter_api_key else {}
            jup = JupiterClient(ApiClient(cfg.live.jupiter_base_url, rl.jupiter_per_sec, headers=headers))
            executor = LiveExecutor(db, cfg, keypair, rpc, jup, feed.sol_usd, cap_sol=live_limits.cap_sol)
        else:
            executor.cap_sol = live_limits.cap_sol

    db = db or getattr(executor, "db", None) or Database(settings.db_path)
    executor = executor or PaperExecutor(db, cfg)
    mode = executor.mode
    if mode == "live" and db.get("live:starting_equity") is None and live_limits:
        db.set("live:starting_equity", live_limits.wallet_sol)

    holder: dict = {}
    held = lambda mint: mint in holder["orch"].held_mints()  # noqa: E731
    scanner = Scanner(market.sources, cfg.scanner, last_seen=db.last_seen_mint, is_held=held,
                      last_stopped=lambda mint: db.last_stop_loss(mint, mode))
    sizer = Sizer(
        max_position_pct=effective_max_position_pct(cfg),
        max_open_positions=cfg.max_open_positions,
        cash_buffer_pct=cfg.cash_buffer_pct,
        min_position_quote=cfg.min_position_quote if mode == "paper" else 0.005,
        reserve_quote=cfg.live.sol_fee_reserve if mode == "live" else 0.0,
    )
    notifier = notifier or build_notifier(settings, list(cfg.alerts.channels), mode)
    def starting_equity() -> float:
        if mode == "paper":
            return float(cfg.starting_equity)
        return float(db.get("live:starting_equity") or 0.0)

    kill = KillSwitch(db, mode, cfg.daily_loss_kill_switch_pct, cfg.total_loss_kill_switch_pct, starting_equity)
    from .config_version import register

    if cfg.entry_confirm is not None:
        raise ValueError("entry_confirm is only supported in shadows: (test it there before the main bot uses it)")
    logger = TradeLogger(db, make_reason_writer(settings), mode, executor.currency,
                         config_version=register(db, cfg, mode))
    orch = Orchestrator(db, cfg, scanner, market.gate, sizer, executor, feed, logger, kill, notifier, market=market)
    orch.exit_only = bool(live_limits and live_limits.exit_only)
    from .shadow import build_shadows

    orch.shadows = build_shadows(cfg, db)
    from .books import build_books

    orch.books = build_books(cfg, db, book_sources)
    holder["orch"] = orch
    return Runtime(settings, cfg, db, executor, orch, kill, notifier, logger, live_limits, market)


def on_process_start(rt: Runtime) -> None:
    """Record the start; alert on crash-loop (too many starts in a short window)."""
    rt.db.record_start(rt.mode)
    rt.db.set("running_status", "running")
    try:  # rule timeline for the daily review; must never block start-up
        from .review import record_rules

        if record_rules(rt.db, rt.cfg):
            rt.logger.info("orchestrator", "rules", "trading rules changed since the last start (recorded)")
    except Exception:  # noqa: BLE001
        log.exception("could not record the rules history")
    window = timedelta(minutes=rt.cfg.alerts.crash_loop_window_minutes)
    n = rt.db.starts_since(utcnow() - window)
    rt.logger.info("orchestrator", "start", f"process started in {rt.mode} mode (start #{n} in last {window})")
    if n >= rt.cfg.alerts.crash_loop_starts:
        rt.notifier.send("crash_loop", f"{n} starts in the last {window}: the service is restarting repeatedly")
    if rt.kill_switch.active:
        rt.notifier.send("kill_switch", "process started with kill switch still active; trading stays halted "
                                        "until the owner runs reset-kill-switch")
    if rt.orchestrator.exit_only and rt.live_limits:
        rt.notifier.send("exit_only", f"wallet {rt.live_limits.wallet_sol:.4f} SOL > cap {rt.live_limits.cap_sol:.4f} "
                                      "SOL with open positions: started in EXIT-ONLY mode (no new buys). "
                                      "Withdraw the excess by hand.")


def on_process_stop(rt: Runtime, reason: str = "shutdown") -> None:
    rt.db.set("running_status", "stopped")
    try:
        rt.write_summary()
    except Exception:  # noqa: BLE001
        log.exception("could not write summary on stop")
    rt.notifier.send("stopped", f"process stopped ({reason})")


__all__ = ["Runtime", "build_runtime", "on_process_start", "on_process_stop", "MultiNotifier"]
