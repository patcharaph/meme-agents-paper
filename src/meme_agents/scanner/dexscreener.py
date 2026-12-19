"""DexScreener: price/liquidity/volume of known tokens (no key). No public 'new pairs' feed exists."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from ..http import ApiClient, SourceError
from ..models import Candidate, Quote

if TYPE_CHECKING:
    from ..markets.base import PriceFeed

log = logging.getLogger(__name__)

DEXSCREENER_BASE = "https://api.dexscreener.com"
SOL_MINT = "So11111111111111111111111111111111111111112"


def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def pair_to_candidate(p: dict, source: str) -> Candidate:
    created = p.get("pairCreatedAt")
    txh1 = (p.get("txns") or {}).get("h1") or {}
    return Candidate(
        chain=p.get("chainId", ""),
        mint=(p.get("baseToken") or {}).get("address", ""),
        pair=p.get("pairAddress", ""),
        symbol=(p.get("baseToken") or {}).get("symbol", ""),
        source=source,
        price_usd=_f(p.get("priceUsd")),
        price_native=_f(p.get("priceNative")) or None,
        liquidity_usd=_f((p.get("liquidity") or {}).get("usd")),
        volume_usd={k: _f(v) for k, v in (p.get("volume") or {}).items()},
        txns_h1=int(txh1.get("buys") or 0) + int(txh1.get("sells") or 0),
        pool_created_at=datetime.fromtimestamp(created / 1000, tz=timezone.utc) if created else None,
        quote_mint=(p.get("quoteToken") or {}).get("address") or None,
    )


def best_pairs_by_token(pairs: list[dict], chain: str) -> dict[str, dict]:
    """Pick the most liquid pair per base token (the most reliable price)."""
    best: dict[str, dict] = {}
    for p in pairs:
        if p.get("chainId") != chain:
            continue
        mint = (p.get("baseToken") or {}).get("address")
        if not mint:
            continue
        liq = _f((p.get("liquidity") or {}).get("usd"))
        if mint not in best or liq > _f((best[mint].get("liquidity") or {}).get("usd")):
            best[mint] = p
    return best


class DexScreenerPriceFeed:
    """Batch price lookups for tokens we already know (open positions, pre-trade re-quote)."""

    def __init__(self, client: ApiClient, chain: str = "solana", fallback: PriceFeed | None = None,
                 thin_liquidity_usd: float = 0):
        self.client = client
        self.chain = chain
        self.fallback = fallback  # asked for the mints left without a price here, and for thin pools
        self.thin_liquidity_usd = thin_liquidity_usd

    def quotes(self, mints: list[str]) -> dict[str, Quote]:
        out: dict[str, Quote] = {}
        for i in range(0, len(mints), 30):  # API max 30 addresses per call
            chunk = mints[i : i + 30]
            pairs = self.client.get_json(f"/tokens/v1/{self.chain}/{','.join(chunk)}", use_cache=False)
            if not isinstance(pairs, list):
                raise SourceError("dexscreener tokens: unexpected payload")
            for mint, p in best_pairs_by_token(pairs, self.chain).items():
                price = _f(p.get("priceUsd"))
                liquidity = _f((p.get("liquidity") or {}).get("usd"))
                # a pair with no liquidity carries a stale price (ORDYNALS, 14 Dec: -93% for 19h, then a fake
                # SL and a fake shadow entry); leave the mint out so callers keep the last good mark
                if price > 0 and liquidity > 0:
                    out[mint] = Quote(
                        mint=mint,
                        price_usd=price,
                        price_native=_f(p.get("priceNative")) or None,
                        liquidity_usd=liquidity,
                    )
        missing = [m for m in mints if m not in out]
        # #38: for ULTIMA DexScreener returned only a ~$50 pool, priced ~7x off the traded pool. A thin pool's
        # price is replaced only by one backed by more liquidity: after a real rug every pool is thin, and
        # that price must still reach the stop loss.
        thin = [m for m in out if out[m].liquidity_usd < self.thin_liquidity_usd]
        if (missing or thin) and self.fallback is not None:
            try:
                alt = self.fallback.quotes(missing + thin)
            except SourceError as e:
                log.warning("fallback price feed failed for %d mints: %s", len(missing + thin), e)
                alt = {}
            for m, q in alt.items():
                if m not in out or q.liquidity_usd > out[m].liquidity_usd:
                    out[m] = q
        return out

    def sol_usd(self) -> float:
        q = self.quotes([SOL_MINT]).get(SOL_MINT)
        if not q or q.price_usd <= 0:
            raise SourceError("could not price SOL/USD from DexScreener")
        return q.price_usd


class DexScreenerSearchSource:
    """Optional scanner: search queries (e.g. trending tickers) for volume signals on known pairs."""

    def __init__(self, client: ApiClient, chain: str, queries: list[str]):
        self.client = client
        self.chain = chain
        self.queries = queries
        self.name = "dexscreener_search"

    def fetch(self) -> list[Candidate]:
        out: list[Candidate] = []
        for q in self.queries:
            payload = self.client.get_json("/latest/dex/search", params={"q": q})
            pairs = (payload or {}).get("pairs")
            if not isinstance(pairs, list):
                raise SourceError("dexscreener search: unexpected payload")
            out += [pair_to_candidate(p, self.name) for p in best_pairs_by_token(pairs, self.chain).values()]
        return out
