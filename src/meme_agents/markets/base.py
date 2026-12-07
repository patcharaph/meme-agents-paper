"""The market adapter interface. One adapter = one asset class on one venue.

An adapter bundles the asset-specific parts the pipeline needs:
  sources     -> scanner sources that emit normalised Candidates
  price_feed  -> quotes for held positions (mark-to-market and exits)
  gate        -> the asset-specific entry check (meme coins: Rug Check; a stock adapter might check halts/news)
  is_open()   -> market hours (crypto: always open; stocks/ETFs/FX would not be)

Execution stays behind executors.base.Executor, sizing in agents.sizer, exits/kill switch in risk.py: they are
shared by every adapter. See docs/multi-asset-design.md.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Protocol, runtime_checkable

from ..models import Candidate, Quote
from ..scanner.base import ScannerSource


@runtime_checkable
class EntryVerdict(Protocol):
    passed: bool
    reasons: list[str]
    facts: dict[str, Any]


@runtime_checkable
class EntryGate(Protocol):
    name: str

    def check(self, c: Candidate) -> EntryVerdict:
        """Raise http.SourceError when the check cannot be made: the caller must NOT trade without it."""
        ...


class PriceFeed(Protocol):
    def quotes(self, mints: list[str]) -> dict[str, Quote]: ...


@runtime_checkable
class MarketAdapter(Protocol):
    name: str  # config key, e.g. "meme_solana"
    asset_class: str  # stored on every trade/position, e.g. "crypto_meme"
    venue: str  # chain or exchange, e.g. "solana"
    sources: list[ScannerSource]
    price_feed: PriceFeed
    gate: EntryGate

    def is_open(self, now: datetime | None = None) -> bool: ...


MarketFactory = Callable[..., MarketAdapter]


class MarketRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, MarketFactory] = {}

    def register(self, name: str, factory: MarketFactory) -> None:
        self._factories[name] = factory

    def names(self) -> list[str]:
        return sorted(self._factories)

    def build(self, name: str, **deps: Any) -> MarketAdapter:
        if name not in self._factories:
            raise KeyError(f"unknown market {name!r}; registered: {self.names()}")
        return self._factories[name](**deps)


def default_markets() -> MarketRegistry:
    from .meme_solana import build_meme_solana

    reg = MarketRegistry()
    reg.register("meme_solana", build_meme_solana)
    return reg
