"""Configuration: rules live in config.yaml (committed), secrets live in .env (never committed).

See SPEC.md §"Configuration". Changing a rule must never require touching pipeline code.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

TIMEZONE = "Asia/Bangkok"
TZ = ZoneInfo(TIMEZONE)


class _Strict(BaseModel):
    # a misspelled safety key in config.yaml must fail loudly, not silently fall back to a default
    model_config = ConfigDict(extra="forbid")


class ScannerConfig(_Strict):
    sources: list[str] = ["geckoterminal_new", "geckoterminal_trending"]
    chain: str = "solana"
    min_age_minutes: float = 10
    max_age_minutes: float = 60 * 24
    min_liquidity_usd: float = 20_000
    min_volume_h1_usd: float = 10_000
    min_txns_h1: int = 50
    # "volume spike": h1 volume vs the average hour of the last 6h
    volume_spike_ratio: float = 2.0
    # a candidate qualifies if it is new (inside the age window) OR spiking
    require_new_or_spike: bool = True
    candidate_cooldown_minutes: float = 120
    # a token whose position was closed on its stop loss is not bought again for this long (0 disables)
    stop_loss_cooldown_minutes: float = 1440
    # pools older than max_age_minutes (or of unknown age) qualify only on a spike at least this large
    old_pool_min_spike_ratio: float = 3.0
    # entries on the new_pool signal alone (no volume spike). None = off.
    # pace = 5m volume x 12 / 1h volume: below 1 the token trades slower now than its last-hour average
    new_pool_min_m5_pace: float | None = None
    new_pool_mint_suffix: str | None = None  # e.g. "pump": only pump.fun mints
    max_candidates_per_scan: int = 10
    dexscreener_queries: list[str] = []
    # only pools quoted in these tokens (e.g. SOL, USDC); empty = any. #38: pools quoted in another meme coin
    # (CALYPSO/ANT, ASTRA/OPENAI) had no USD price on DexScreener, and their USD value moves with that coin too
    allowed_quote_mints: list[str] = []
    # mark prices: a DexScreener pool below this liquidity is cross-checked with GeckoTerminal, whose price wins
    # when it is backed by more liquidity (0 = off)
    thin_pool_liquidity_usd: float = 1000


class RugCheckConfig(_Strict):
    max_score_normalised: float = 30  # RugCheck: 0..100, higher = riskier
    reject_mint_authority: bool = True
    reject_freeze_authority: bool = True
    reject_rugged: bool = True
    reject_danger_risks: bool = True
    min_liquidity_usd: float = 20_000
    max_single_holder_pct: float = 15
    max_top10_holders_pct: float = 40
    min_lp_locked_pct: float = 0  # 0 disables


class PaperFillConfig(_Strict):
    """Paper fill model. slippage_pct = base_slippage_pct + impact_multiplier * size / (liquidity/2) * 100."""

    fee_pct: float = 0.25  # pool (LP) fee per side, % of notional
    network_fee_quote: float = 0.01  # flat per-trade network/priority fee in quote currency
    # live-cost realism (defaults 0 = old model; config.yaml sets values measured against live, see SPEC):
    platform_fee_pct: float = 0  # Jupiter /order fee per side for most tokens
    platform_fee_pct_new_token: float = 0  # same, for tokens whose pool is < 24h old (Jupiter: token age)
    network_fee_pct: float = 0  # priority + signature fees per side as % of a typical live trade size
    base_slippage_pct: float = 0.3
    impact_multiplier: float = 1.0


class EntryConfirmConfig(_Strict):
    """Wait before buying (#25): a passed candidate is bought only after delay_minutes, at the price then, and only
    if that price is at least min_change_pct above the price when it was found (None = any price). Shadows only."""

    delay_minutes: float = Field(10, gt=0, le=60)
    min_change_pct: float | None = 0
    # no quote by delay + this -> the candidate is dropped
    max_wait_extra_minutes: float = Field(2, ge=0, le=30)


class LiveConfig(_Strict):
    """Live-mode knobs. Safety-critical values are validated by safety.check_live_startup()."""

    max_wallet_thb: float | None = None
    max_wallet_sol: float | None = None
    thb_per_usd: float | None = None  # manual FX rate used for MAX_WALLET_THB -> SOL; documented in SPEC
    max_position_pct: float | None = None  # per-trade cap in live mode; must be in (0, 20]
    min_lp_locked_pct: float = 80  # live-only Rug Check floor; unknown LP lock -> reject
    auto_topup_enabled: bool = False  # must stay false; there is no top-up code at all
    sol_fee_reserve: float = 0.02  # SOL kept back for fees/rent, never sized into trades
    jupiter_base_url: str = "https://api.jup.ag/swap/v2"
    priority_fee_lamports: int | None = None  # exact fee; None = Jupiter picks, bounded by the caps below
    # caps on Jupiter's automatic priority fee (+ tips), lamports per swap: sent as priorityFeeLamports with
    # broadcastFeeType=maxCap, and any order quoting more is refused. Exits get more room: a stuck stop is worse.
    max_priority_fee_lamports_entry: int = 100_000
    max_priority_fee_lamports_exit: int = 1_000_000
    close_token_accounts: bool = True  # close the emptied token account after a full sell (rent back to wallet)
    max_attempts: int = 3  # re-quote + re-sign + execute attempts (only after the previous tx provably expired)
    simulate_before_send: bool = True  # simulateTransaction on our RPC before /execute
    blockhash_expiry_s: float = 90  # fallback when the order has no lastValidBlockHeight
    max_swap_seconds: float = 300  # total blocking budget of one swap incl. re-quotes; then fail or pending
    max_wallet_overshoot_pct: float = 10  # refuse new buys if wallet > cap * (1 + this/100)
    confirm_timeout_s: float = 60
    confirm_poll_s: float = 2


class RateLimits(_Strict):
    geckoterminal_per_min: float = 10  # docs disagree (10 vs 30); be conservative
    dexscreener_per_min: float = 250  # pair/token endpoints ~300/min
    rugcheck_per_sec: float = 1  # docs disagree (1 vs 3); be conservative
    jupiter_per_sec: float = 0.5  # keyless tier
    cache_ttl_s: float = 30


class AlertsConfig(_Strict):
    channels: list[Literal["log", "webhook", "line", "email"]] = ["log", "webhook", "line", "email"]
    crash_loop_starts: int = 3
    crash_loop_window_minutes: float = 10


class RiskConfig(_Strict):
    mode: Literal["paper", "live"] = "paper"
    market: str = "meme_solana"  # which markets.MarketAdapter to run; see docs/multi-asset-design.md
    quote_currency: str = "USD"
    starting_equity: float = 1000.0  # DEMO number for paper mode
    max_position_pct: float | None = 5
    min_position_quote: float = 5
    max_open_positions: int | None = 3
    cash_buffer_pct: float = 10  # keep this % of equity uninvested
    stop_loss_pct: float = 15
    take_profit_pct: float = 50
    trailing_stop_pct: float | None = 12  # 0/None disables
    trailing_activate_pct: float = 15  # trailing arms once price is this % above entry
    trailing_floor_pct: float = 0  # once armed, the trailing stop never sits below entry + this % (0 = off)
    max_hold_minutes: float | None = 240  # time exit ("timeout"); None disables
    max_slippage_pct: float = 2  # entries (and the paper/live quote cap for opens)
    max_exit_slippage_pct: float = 15  # exits: a stop loss that cannot fill is worse than a bad fill
    exit_critical_failures: int = 5  # Nth failed exit in a row -> one critical alert, then quiet until it closes
    daily_loss_kill_switch_pct: float | None = 20
    total_loss_kill_switch_pct: float | None = 50  # cumulative loss from starting equity; None disables
    kill_switch_close_positions: bool = True
    scan_interval_s: float = 60
    # keep recording prices of a closed position until this long after it OPENED (replay data for rules that would
    # have held longer). Default: a little past max_hold_minutes. 0 disables post-close recording.
    watch_after_close_minutes: float = 300
    mark_interval_s: float = 20
    paper: PaperFillConfig = PaperFillConfig()
    scanner: ScannerConfig = ScannerConfig()
    rugcheck: RugCheckConfig = RugCheckConfig()
    live: LiveConfig = LiveConfig()
    rate_limits: RateLimits = RateLimits()
    alerts: AlertsConfig = AlertsConfig()
    # shadow portfolios: name -> overrides of the keys above (always paper; see shadow.py)
    shadows: dict[str, dict] = {}
    # market books: other asset classes as separate paper portfolios (always paper; see books.py)
    books: dict[str, dict] = {}
    # confirmed entries (shadows only for now; build_runtime refuses it for the main bot). None = buy at once.
    entry_confirm: EntryConfirmConfig | None = None

    @model_validator(mode="after")
    def _trailing_floor_below_activation(self) -> "RiskConfig":
        if self.trailing_floor_pct and self.trailing_floor_pct >= self.trailing_activate_pct:
            raise ValueError(f"trailing_floor_pct {self.trailing_floor_pct} must be below trailing_activate_pct "
                             f"{self.trailing_activate_pct}, or every trade would exit the moment trailing arms")
        return self


def effective_max_position_pct(cfg: "RiskConfig") -> float | None:
    return cfg.live.max_position_pct if cfg.mode == "live" else cfg.max_position_pct


def effective_rugcheck(cfg: "RiskConfig") -> RugCheckConfig:
    """Live mode never trades a token whose LP lock is unknown or below live.min_lp_locked_pct."""
    if cfg.mode != "live":
        return cfg.rugcheck
    return cfg.rugcheck.model_copy(update={
        "min_lp_locked_pct": max(cfg.rugcheck.min_lp_locked_pct, cfg.live.min_lp_locked_pct)})


class Settings(BaseSettings):
    """Environment (.env on the VPS). Secrets only ever come from here."""

    # env_ignore_empty: `cp .env.example .env` (all values blank) must start cleanly in paper mode
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore",
                                      env_ignore_empty=True)

    mode: Literal["paper", "live"] | None = Field(default=None, alias="MODE")
    live_confirm: str | None = Field(default=None, alias="LIVE_CONFIRM")
    config_path: Path = Field(default=Path("config.yaml"), alias="CONFIG_PATH")
    db_path: Path = Field(default=Path("data/meme_agents.db"), alias="DB_PATH")
    reports_dir: Path = Field(default=Path("reports"), alias="REPORTS_DIR")

    # live-mode safety overrides (env wins over config.yaml)
    max_wallet_thb: float | None = Field(default=None, alias="MAX_WALLET_THB")
    max_wallet_sol: float | None = Field(default=None, alias="MAX_WALLET_SOL")
    max_open_positions: int | None = Field(default=None, alias="MAX_OPEN_POSITIONS")

    # live-mode secrets
    wallet_private_key: SecretStr | None = Field(default=None, alias="WALLET_PRIVATE_KEY")
    solana_rpc_url: str | None = Field(default=None, alias="SOLANA_RPC_URL")
    jupiter_api_key: SecretStr | None = Field(default=None, alias="JUPITER_API_KEY")

    # LLM (reasons only)
    reason_writer: Literal["mock", "openrouter"] = Field(default="mock", alias="REASON_WRITER")
    openrouter_api_key: SecretStr | None = Field(default=None, alias="OPENROUTER_API_KEY")
    openrouter_model: str = Field(default="meta-llama/llama-3.1-8b-instruct", alias="OPENROUTER_MODEL")

    # daily Claude review (python -m meme_agents review) via OpenRouter, reusing OPENROUTER_API_KEY above.
    # Report only, never in the trading decision path.
    review_model: str = Field(default="anthropic/claude-opus-5.5", alias="REVIEW_MODEL")

    # alerts
    alert_webhook_url: SecretStr | None = Field(default=None, alias="ALERT_WEBHOOK_URL")
    line_channel_token: SecretStr | None = Field(default=None, alias="LINE_CHANNEL_TOKEN")
    line_to: str | None = Field(default=None, alias="LINE_TO")
    smtp_host: str | None = Field(default=None, alias="SMTP_HOST")
    smtp_port: int = Field(default=587, alias="SMTP_PORT")
    smtp_user: str | None = Field(default=None, alias="SMTP_USER")
    smtp_password: SecretStr | None = Field(default=None, alias="SMTP_PASSWORD")
    alert_email_from: str | None = Field(default=None, alias="ALERT_EMAIL_FROM")
    alert_email_to: str | None = Field(default=None, alias="ALERT_EMAIL_TO")

    run_worker: bool = Field(default=True, alias="RUN_WORKER")


def load_risk_config(path: Path | str | None, settings: Settings | None = None) -> RiskConfig:
    data: dict = {}
    if path and Path(path).exists():
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    cfg = RiskConfig.model_validate(data)
    if settings is not None:
        if settings.mode:
            cfg.mode = settings.mode
        if settings.max_wallet_thb is not None:
            cfg.live.max_wallet_thb = settings.max_wallet_thb
        if settings.max_wallet_sol is not None:
            cfg.live.max_wallet_sol = settings.max_wallet_sol
        if settings.max_open_positions is not None:
            cfg.max_open_positions = settings.max_open_positions
    return cfg
