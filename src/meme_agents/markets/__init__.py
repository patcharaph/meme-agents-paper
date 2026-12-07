"""Market adapters: everything asset-specific (where candidates come from, how prices are read, which
entry gate applies, when the market is open). The orchestrator, sizer, risk rules and logger stay generic."""

from .base import EntryGate, EntryVerdict, MarketAdapter, MarketRegistry, default_markets

__all__ = ["EntryGate", "EntryVerdict", "MarketAdapter", "MarketRegistry", "default_markets"]
