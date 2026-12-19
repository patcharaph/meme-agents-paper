"""GeckoTerminal public API: discovery of new and trending pools (no key; low, disputed rate limit)."""

from __future__ import annotations

from datetime import datetime

from ..http import ApiClient, SourceError
from ..models import Candidate, Quote

GECKO_BASE = "https://api.geckoterminal.com/api/v2"
GECKO_HEADERS = {"Accept": "application/json;version=20230203"}


def _f(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _strip(prefixed_id: str | None, chain: str) -> str:
    if not prefixed_id:
        return ""
    p = f"{chain}_"
    return prefixed_id[len(p):] if prefixed_id.startswith(p) else prefixed_id


def parse_pools(payload: dict, chain: str, source: str) -> list[Candidate]:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise SourceError(f"{source}: unexpected payload")
    out: list[Candidate] = []
    for pool in payload["data"]:
        a = pool.get("attributes") or {}
        rel = pool.get("relationships") or {}
        mint = _strip(((rel.get("base_token") or {}).get("data") or {}).get("id"), chain)
        if not mint:
            continue
        created = a.get("pool_created_at")
        tx_h1 = (a.get("transactions") or {}).get("h1") or {}
        vol = {k: _f(v) for k, v in (a.get("volume_usd") or {}).items()}
        name = a.get("name") or ""
        out.append(
            Candidate(
                chain=chain,
                mint=mint,
                pair=a.get("address") or _strip(pool.get("id"), chain),
                symbol=name.split(" / ")[0].strip() or mint[:6],
                source=source,
                price_usd=_f(a.get("base_token_price_usd")),
                price_native=_f(a.get("base_token_price_native_currency")) or None,
                liquidity_usd=_f(a.get("reserve_in_usd")),
                volume_usd=vol,
                txns_h1=int(tx_h1.get("buys") or 0) + int(tx_h1.get("sells") or 0),
                pool_created_at=datetime.fromisoformat(created.replace("Z", "+00:00")) if created else None,
                quote_mint=_strip(((rel.get("quote_token") or {}).get("data") or {}).get("id"), chain) or None,
            )
        )
    return out


class GeckoTerminalSource:
    def __init__(self, client: ApiClient, feed: str, chain: str = "solana"):
        assert feed in ("new_pools", "trending_pools")
        self.client = client
        self.feed = feed
        self.chain = chain
        self.name = f"geckoterminal_{feed.split('_')[0]}"

    def fetch(self) -> list[Candidate]:
        payload = self.client.get_json(f"/networks/{self.chain}/{self.feed}")
        return parse_pools(payload, self.chain, self.name)


class GeckoTerminalPriceFeed:
    """Token prices from GeckoTerminal, as a fallback for mints DexScreener cannot price (#38: pools quoted in
    another meme coin, such as CALYPSO/ANT, have no USD price there, and some pools are left out). Responses are
    cached (cache_ttl_s) so marking every 10 s stays within GeckoTerminal's low rate limit."""

    def __init__(self, client: ApiClient, chain: str = "solana"):
        self.client = client
        self.chain = chain

    def quotes(self, mints: list[str]) -> dict[str, Quote]:
        out: dict[str, Quote] = {}
        for i in range(0, len(mints), 30):  # API max 30 addresses per call
            payload = self.client.get_json(f"/networks/{self.chain}/tokens/multi/{','.join(mints[i : i + 30])}")
            if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
                raise SourceError("geckoterminal tokens: unexpected payload")
            for t in payload["data"]:
                a = t.get("attributes") or {}
                price, liquidity = _f(a.get("price_usd")), _f(a.get("total_reserve_in_usd"))
                if a.get("address") and price > 0 and liquidity > 0:
                    out[a["address"]] = Quote(mint=a["address"], price_usd=price, liquidity_usd=liquidity)
        return out
