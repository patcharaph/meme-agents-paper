"""Live-mode start gate. MODE=live refuses to start unless every check passes.

Hard ceilings below encode the owner's written approval of 6 Dec 2026 11:14 (Asia/Bangkok): a separate wallet,
budget about 1,000 THB, per-trade cap 10-20%, daily kill switch at -20%, no automatic top-ups. Raising any of
them is a code change that needs new written approval from the owner; config can only go lower.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .config import RiskConfig, Settings, effective_rugcheck

HARD_MAX_WALLET_THB = 1000.0
HARD_MAX_WALLET_SOL = 1.0  # independent of any price feed: a bad SOL/USD quote cannot widen the cap
HARD_MAX_POSITION_PCT = 20.0
HARD_MAX_KILL_SWITCH_PCT = 20.0
HARD_MAX_SLIPPAGE_PCT = 5.0
HARD_MAX_EXIT_SLIPPAGE_PCT = 25.0
HARD_MAX_OPEN_POSITIONS = 3
THB_PER_USD_RANGE = (25.0, 60.0)  # sanity band for the manual FX rate
# Markets the owner has approved for live trading. Every new market adapter runs paper-only until the owner
# approves it in writing and it is added here (a code change, reviewed like the ceilings above).
LIVE_APPROVED_MARKETS = frozenset({"meme_solana"})


class LiveStartRefused(RuntimeError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("MODE=live refused to start:\n  - " + "\n  - ".join(problems))


@dataclass
class LiveLimits:
    cap_sol: float
    wallet_sol: float
    sol_usd: float
    thb_per_usd: float
    exit_only: bool = False  # wallet over cap at restart with open positions: manage exits, never buy


def static_live_problems(settings: Settings, cfg: RiskConfig) -> list[str]:
    """Checks that need no network. Order matters only for readability."""
    p: list[str] = []
    if (settings.live_confirm or "").strip().lower() != "yes":
        p.append("LIVE_CONFIRM=yes is not set in the environment (.env on the VPS)")
    if cfg.market not in LIVE_APPROVED_MARKETS:
        p.append(f"market {cfg.market!r} is paper-only: not in safety.LIVE_APPROVED_MARKETS "
                 f"{sorted(LIVE_APPROVED_MARKETS)} (needs the owner's written approval)")
    lv = cfg.live
    if lv.max_wallet_thb is None and lv.max_wallet_sol is None:
        p.append("wallet cap missing: set MAX_WALLET_THB (or MAX_WALLET_SOL)")
    if lv.max_wallet_thb is not None and not (0 < lv.max_wallet_thb <= HARD_MAX_WALLET_THB):
        p.append(f"MAX_WALLET_THB={lv.max_wallet_thb} must be in (0, {HARD_MAX_WALLET_THB:.0f}]")
    if lv.max_wallet_sol is not None and not (0 < lv.max_wallet_sol <= HARD_MAX_WALLET_SOL):
        p.append(f"MAX_WALLET_SOL={lv.max_wallet_sol} must be in (0, {HARD_MAX_WALLET_SOL}]")
    lo, hi = THB_PER_USD_RANGE
    if lv.thb_per_usd is None:
        p.append("live.thb_per_usd missing: needed to enforce the THB wallet ceiling in SOL")
    elif not (lo <= lv.thb_per_usd <= hi):
        p.append(f"live.thb_per_usd={lv.thb_per_usd} outside sanity range [{lo:.0f}, {hi:.0f}]")
    if lv.max_position_pct is None or not (0 < lv.max_position_pct <= HARD_MAX_POSITION_PCT):
        p.append(f"per-trade cap live.max_position_pct must be set in (0, {HARD_MAX_POSITION_PCT:.0f}]")
    if cfg.max_open_positions is None or not (0 < cfg.max_open_positions <= HARD_MAX_OPEN_POSITIONS):
        p.append(f"MAX_OPEN_POSITIONS must be set in (0, {HARD_MAX_OPEN_POSITIONS}]")
    k = cfg.daily_loss_kill_switch_pct
    if k is None or not (0 < k <= HARD_MAX_KILL_SWITCH_PCT):
        p.append(f"daily_loss_kill_switch_pct must be set in (0, {HARD_MAX_KILL_SWITCH_PCT:.0f}]")
    if lv.auto_topup_enabled:
        p.append("auto_topup_enabled must be false: automatic top-ups are forbidden")
    if not (0 < cfg.max_slippage_pct <= HARD_MAX_SLIPPAGE_PCT):
        p.append(f"max_slippage_pct must be in (0, {HARD_MAX_SLIPPAGE_PCT:.0f}]")
    if not (0 < cfg.max_exit_slippage_pct <= HARD_MAX_EXIT_SLIPPAGE_PCT):
        p.append(f"max_exit_slippage_pct must be in (0, {HARD_MAX_EXIT_SLIPPAGE_PCT:.0f}]")
    if effective_rugcheck(cfg).min_lp_locked_pct <= 0:
        p.append("live Rug Check needs min_lp_locked_pct > 0 (unknown LP lock must be rejected)")
    if not settings.wallet_private_key or not settings.wallet_private_key.get_secret_value().strip():
        p.append("WALLET_PRIVATE_KEY missing (must live only in .env on the VPS)")
    if not settings.solana_rpc_url:
        p.append("SOLANA_RPC_URL missing")
    return p


def wallet_cap_sol(cfg: RiskConfig, sol_usd: float) -> float:
    """cap_sol = min(HARD_MAX_WALLET_SOL, MAX_WALLET_SOL, MAX_WALLET_THB / thb_per_sol, 1000 / thb_per_sol)."""
    thb_per_sol = cfg.live.thb_per_usd * sol_usd
    caps = [HARD_MAX_WALLET_SOL, HARD_MAX_WALLET_THB / thb_per_sol]
    if cfg.live.max_wallet_thb is not None:
        caps.append(cfg.live.max_wallet_thb / thb_per_sol)
    if cfg.live.max_wallet_sol is not None:
        caps.append(cfg.live.max_wallet_sol)
    return min(caps)


def check_live_startup(
    settings: Settings,
    cfg: RiskConfig,
    wallet_balance_sol: Callable[[], float],
    sol_usd: Callable[[], float],
    has_open_positions: bool = False,
) -> LiveLimits:
    problems = static_live_problems(settings, cfg)
    if problems:
        raise LiveStartRefused(problems)
    try:
        price = sol_usd()
    except Exception as e:  # noqa: BLE001
        raise LiveStartRefused([f"cannot price SOL/USD to enforce the wallet cap: {e}"]) from e
    if price <= 0:
        raise LiveStartRefused(["SOL/USD price is not positive"])
    cap = wallet_cap_sol(cfg, price)
    try:
        bal = wallet_balance_sol()
    except Exception as e:  # noqa: BLE001
        raise LiveStartRefused([f"cannot read wallet balance: {e}"]) from e
    if bal > cap and has_open_positions:
        # refusing to start would leave open positions without stop losses: start in exit-only mode instead
        return LiveLimits(cap_sol=cap, wallet_sol=bal, sol_usd=price, thb_per_usd=cfg.live.thb_per_usd,
                          exit_only=True)
    if bal > cap:
        raise LiveStartRefused([
            f"wallet balance {bal:.4f} SOL exceeds cap {cap:.4f} SOL "
            f"(~{cfg.live.thb_per_usd * price * cap:,.0f} THB); withdraw the excess, never top up automatically"
        ])
    return LiveLimits(cap_sol=cap, wallet_sol=bal, sol_usd=price, thb_per_usd=cfg.live.thb_per_usd)
