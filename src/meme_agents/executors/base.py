"""The one Executor interface shared by PaperExecutor and LiveExecutor. Agents only talk to this."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from ..models import Candidate, Fill, Position, Quote, TradeIntent


@dataclass
class EquityView:
    equity: float
    cash: float
    positions_value: float
    currency: str


@runtime_checkable
class Executor(Protocol):
    mode: str
    currency: str

    def open(self, intent: TradeIntent) -> Fill: ...

    def close(self, position_id: int, reason: str) -> Fill: ...

    def get_equity(self) -> EquityView: ...

    def get_positions(self) -> list[Position]: ...

    def mark_to_market(self, quotes: dict[str, Quote]) -> None: ...

    def price_of(self, c: Candidate) -> float:
        """Reference price of a candidate in this executor's quote currency."""
        ...


def slippage_estimate_pct(size_usd: float, liquidity_usd: float, base_pct: float, impact_multiplier: float) -> float:
    """Constant-product approximation: impact ~= trade size / one side of the pool (liquidity/2).

    slippage_pct = base_pct + impact_multiplier * size / (liquidity / 2) * 100
    Infinite when liquidity is unknown/zero, so the slippage cap rejects the trade.
    """
    if liquidity_usd <= 0:
        return float("inf")
    return base_pct + impact_multiplier * size_usd / (liquidity_usd / 2) * 100
