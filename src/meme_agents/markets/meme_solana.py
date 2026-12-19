"""First adapter: Solana meme coins. Sources GeckoTerminal/DexScreener, prices DexScreener (GeckoTerminal fallback), gate RugCheck.

This is the wiring that used to live inline in runtime.build_runtime; behaviour is unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..agents.rugcheck import RUGCHECK_BASE, RugCheckAgent, RugCheckClient
from ..config import RiskConfig, effective_rugcheck
from ..http import ApiClient
from ..scanner.base import ScannerSource, SourceRegistry, default_registry
from ..scanner.dexscreener import DEXSCREENER_BASE, DexScreenerPriceFeed
from ..scanner.geckoterminal import GECKO_BASE, GECKO_HEADERS, GeckoTerminalPriceFeed
from .base import EntryGate, PriceFeed

ASSET_CLASS = "crypto_meme"


@dataclass
class MemeSolanaMarket:
    sources: list[ScannerSource]
    price_feed: PriceFeed
    gate: EntryGate
    venue: str = "solana"
    name: str = "meme_solana"
    asset_class: str = ASSET_CLASS

    def is_open(self, now: datetime | None = None) -> bool:
        return True  # DEX trading never closes


def build_meme_solana(
    cfg: RiskConfig,
    *,
    registry: SourceRegistry | None = None,
    price_feed: PriceFeed | None = None,
    rugcheck_client: RugCheckClient | None = None,
) -> MemeSolanaMarket:
    rl = cfg.rate_limits
    dex = ApiClient(DEXSCREENER_BASE, rl.dexscreener_per_min / 60, cache_ttl_s=rl.cache_ttl_s)
    gecko = ApiClient(GECKO_BASE, rl.geckoterminal_per_min / 60, cache_ttl_s=rl.cache_ttl_s, headers=GECKO_HEADERS)
    sources = (registry or default_registry()).build(
        cfg.scanner.sources, gecko=gecko, dexscreener=dex, chain=cfg.scanner.chain,
        dexscreener_queries=cfg.scanner.dexscreener_queries,
    )
    feed = price_feed or DexScreenerPriceFeed(dex, cfg.scanner.chain,
                                              fallback=GeckoTerminalPriceFeed(gecko, cfg.scanner.chain),
                                              thin_liquidity_usd=cfg.scanner.thin_pool_liquidity_usd)
    rug = RugCheckAgent(rugcheck_client or RugCheckClient(ApiClient(RUGCHECK_BASE, rl.rugcheck_per_sec,
                                                                    cache_ttl_s=300)), effective_rugcheck(cfg))
    return MemeSolanaMarket(sources=sources, price_feed=feed, gate=rug, venue=cfg.scanner.chain)
