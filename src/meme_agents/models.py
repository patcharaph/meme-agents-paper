"""Plain data types passed between agents."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TradeState(StrEnum):
    CANDIDATE = "CANDIDATE"
    REJECTED = "REJECTED"
    SIZED = "SIZED"
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    FAILED = "FAILED"


class CloseReason(StrEnum):
    TP = "tp"
    SL = "sl"
    TRAILING_STOP = "trailing_stop"
    TIMEOUT = "timeout"
    MANUAL = "manual"
    KILL_SWITCH = "kill_switch"
    SCANNER_INVALIDATED = "scanner_invalidated"


@dataclass
class Candidate:
    """Normalised scanner output. All USD figures; age in minutes."""

    chain: str
    mint: str
    pair: str
    symbol: str
    source: str
    price_usd: float
    liquidity_usd: float
    volume_usd: dict[str, float] = field(default_factory=dict)  # m5/h1/h6/h24
    txns_h1: int = 0
    pool_created_at: datetime | None = None
    price_native: float | None = None  # price in the pair's quote token (SOL for SOL pairs)
    signals: list[str] = field(default_factory=list)
    asset_class: str = "crypto_meme"  # set by the market adapter's sources; stored on the trade and position
    quote_mint: str | None = None  # the pool's other token (SOL, USDC, or another coin); None = unknown

    def age_minutes(self, now: datetime | None = None) -> float | None:
        if self.pool_created_at is None:
            return None
        return ((now or utcnow()) - self.pool_created_at).total_seconds() / 60

    def summary(self) -> dict[str, Any]:
        d = asdict(self)
        d["pool_created_at"] = self.pool_created_at.isoformat() if self.pool_created_at else None
        return d


@dataclass
class Quote:
    """A price observation used for marking and exits."""

    mint: str
    price_usd: float
    liquidity_usd: float
    price_native: float | None = None
    ts: datetime = field(default_factory=utcnow)


@dataclass
class TradeIntent:
    candidate: Candidate
    size_quote: float  # amount of quote currency to spend
    ref_price: float  # reference price in quote currency per token
    reason: str = ""
    trade_id: int | None = None


@dataclass
class Fill:
    ok: bool
    side: str  # "buy" | "sell"
    mint: str
    ref_price: float = 0.0
    fill_price: float = 0.0
    qty: float = 0.0  # tokens
    notional: float = 0.0  # quote currency (before fee)
    fee: float = 0.0
    slippage_pct: float = 0.0
    error: str | None = None
    signature: str | None = None
    position_id: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class Position:
    id: int
    trade_id: int
    mint: str
    symbol: str
    pair: str
    qty: float
    entry_price: float
    cost: float  # quote spent incl. fee
    opened_at: datetime
    high_water: float
    last_price: float
    liquidity_usd: float = 0.0

    @property
    def market_value(self) -> float:
        return self.qty * self.last_price
