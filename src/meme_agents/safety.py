"""Live-mode start gate. MODE=live refuses to start unless every check passes.

Hard ceilings below encode the owner's written approval of 6 Dec 2026 11:14 (Asia/Bangkok): a separate wallet,
budget about 1,000 THB, per-trade cap 10-20%, daily kill switch at -20%, no automatic top-ups. Raising any of
them is a code change that needs new written approval from the owner; config can only go lower.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .config import RiskConfig, Settings

HARD_MAX_WALLET_THB = 1000.0
HARD_MAX_POSITION_PCT = 20.0
HARD_MAX_KILL_SWITCH_PCT = 20.0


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


def static_live_problems(settings: Settings, cfg: RiskConfig) -> list[str]:
    """Checks that need no network. Order matters only for readability."""
    p: list[str] = []
    if (settings.live_confirm or "").strip().lower() != "yes":
        p.append("LIVE_CONFIRM=yes is not set in the environment (.env on the VPS)")
    lv = cfg.live
    if lv.max_wallet_thb is None and lv.max_wallet_sol is None:
        p.append("wallet cap missing: set MAX_WALLET_THB (or MAX_WALLET_SOL)")
    if lv.max_wallet_thb is not None and not (0 < lv.max_wallet_thb <= HARD_MAX_WALLET_THB):
        p.append(f"MAX_WALLET_THB={lv.max_wallet_thb} must be in (0, {HARD_MAX_WALLET_THB:.0f}]")
    if lv.max_wallet_sol is not None and lv.max_wallet_sol <= 0:
        p.append("MAX_WALLET_SOL must be > 0")
    if not lv.thb_per_usd or lv.thb_per_usd <= 0:
        p.append("live.thb_per_usd missing: needed to enforce the THB wallet ceiling in SOL")
    if lv.max_position_pct is None or not (0 < lv.max_position_pct <= HARD_MAX_POSITION_PCT):
        p.append(f"per-trade cap live.max_position_pct must be set in (0, {HARD_MAX_POSITION_PCT:.0f}]")
    if cfg.max_open_positions is None or cfg.max_open_positions <= 0:
        p.append("MAX_OPEN_POSITIONS missing or not > 0")
    k = cfg.daily_loss_kill_switch_pct
    if k is None or not (0 < k <= HARD_MAX_KILL_SWITCH_PCT):
        p.append(f"daily_loss_kill_switch_pct must be set in (0, {HARD_MAX_KILL_SWITCH_PCT:.0f}]")
    if lv.auto_topup_enabled:
        p.append("auto_topup_enabled must be false: automatic top-ups are forbidden")
    if cfg.max_slippage_pct <= 0:
        p.append("max_slippage_pct must be > 0")
    if not settings.wallet_private_key or not settings.wallet_private_key.get_secret_value().strip():
        p.append("WALLET_PRIVATE_KEY missing (must live only in .env on the VPS)")
    if not settings.solana_rpc_url:
        p.append("SOLANA_RPC_URL missing")
    return p


def wallet_cap_sol(cfg: RiskConfig, sol_usd: float) -> float:
    """cap_sol = min(MAX_WALLET_SOL, MAX_WALLET_THB / (thb_per_usd * sol_usd), HARD_MAX_WALLET_THB / (...))."""
    thb_per_sol = cfg.live.thb_per_usd * sol_usd
    caps = [HARD_MAX_WALLET_THB / thb_per_sol]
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
    if bal > cap:
        raise LiveStartRefused([
            f"wallet balance {bal:.4f} SOL exceeds cap {cap:.4f} SOL "
            f"(~{cfg.live.thb_per_usd * price * cap:,.0f} THB); withdraw the excess, never top up automatically"
        ])
    return LiveLimits(cap_sol=cap, wallet_sol=bal, sol_usd=price, thb_per_usd=cfg.live.thb_per_usd)
