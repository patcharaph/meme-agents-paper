"""Sizer agent: position size from current equity and config caps. If a rule fails, no trade."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class SizeDecision:
    ok: bool
    size_quote: float = 0.0
    reason: str = ""


class Sizer:
    name = "sizer"

    def __init__(
        self,
        max_position_pct: float | None,
        max_open_positions: int | None,
        cash_buffer_pct: float = 0.0,
        min_position_quote: float = 0.0,
        reserve_quote: float = 0.0,
    ):
        self.max_position_pct = max_position_pct
        self.max_open_positions = max_open_positions
        self.cash_buffer_pct = cash_buffer_pct
        self.min_position_quote = min_position_quote
        self.reserve_quote = reserve_quote  # e.g. SOL kept for fees in live mode

    def size(self, equity: float, cash: float, open_positions: int, kill_switch: bool = False) -> SizeDecision:
        if kill_switch:
            return SizeDecision(False, reason="kill switch active: no new positions")
        if not self.max_position_pct or self.max_position_pct <= 0:
            return SizeDecision(False, reason="max_position_pct not configured")
        if not self.max_open_positions or self.max_open_positions <= 0:
            return SizeDecision(False, reason="max_open_positions not configured")
        if open_positions >= self.max_open_positions:
            return SizeDecision(False, reason=f"open positions {open_positions} >= max {self.max_open_positions}")
        if equity <= 0:
            return SizeDecision(False, reason="no equity")
        cap = equity * self.max_position_pct / 100
        buffer = equity * self.cash_buffer_pct / 100 + self.reserve_quote
        available = cash - buffer
        size = min(cap, available)
        if size < self.min_position_quote or size <= 0:
            return SizeDecision(
                False,
                reason=f"size {size:.4f} below minimum {self.min_position_quote} "
                f"(cap {cap:.4f}, cash {cash:.4f}, buffer {buffer:.4f})",
            )
        why = f"{self.max_position_pct}% of equity {equity:.4f} = {cap:.4f}"
        if size < cap:
            why += f", limited by cash after buffer to {size:.4f}"
        return SizeDecision(True, size_quote=round(size, 9), reason=why)
