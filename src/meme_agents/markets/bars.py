"""OHLC bar and price sources for the non-meme paper books (no API keys needed).

- BinanceBars: BTC/ETH (and other spot pairs) from Binance's public market-data mirror, 24/7.
- YahooBars:   US-listed ETFs (GLD for gold, SPY, QQQ, ...) from Yahoo Finance's chart endpoint, with the
               exchange's current regular session as market hours. Unofficial endpoint: any failure is a
               SourceError, so the book simply skips that round (never trades on missing data).

Only CLOSED bars are returned: a strategy never sees the bar that is still forming.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol

from ..http import ApiClient, SourceError
from ..models import Quote, utcnow

BINANCE_BASE = "https://data-api.binance.vision"
YAHOO_BASE = "https://query1.finance.yahoo.com"
YAHOO_HEADERS = {"User-Agent": "Mozilla/5.0"}  # the chart endpoint refuses unknown agents
INTERVAL_S = {"15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}
_YAHOO_RANGE = {"15m": "1mo", "30m": "1mo", "1h": "3mo", "4h": "1y", "1d": "2y"}


@dataclass
class Bar:
    ts: datetime  # bar open time, UTC
    open: float
    high: float
    low: float
    close: float


class BarSource(Protocol):
    name: str
    venue: str

    def bars(self, symbol: str, interval: str, limit: int) -> list[Bar]: ...
    def quotes(self, symbols: list[str]) -> dict[str, Quote]: ...
    def is_open(self, now: datetime | None = None) -> bool: ...
    def display(self, symbol: str) -> str: ...
    def asset_class(self, symbol: str) -> str: ...


def _closed(bars: list[Bar], interval: str, now: datetime) -> list[Bar]:
    step = INTERVAL_S[interval]
    return [b for b in bars if b.ts.timestamp() + step <= now.timestamp()]


class BinanceBars:
    name = "binance"
    venue = "binance"

    def __init__(self, api: ApiClient):
        self.api = api

    def bars(self, symbol: str, interval: str, limit: int) -> list[Bar]:
        rows = self.api.get_json("/api/v3/klines", {"symbol": symbol, "interval": interval, "limit": limit + 1})
        if not isinstance(rows, list):
            raise SourceError(f"binance klines {symbol}: unexpected payload")
        out = [Bar(datetime.fromtimestamp(r[0] / 1000, timezone.utc), float(r[1]), float(r[2]), float(r[3]),
                   float(r[4])) for r in rows]
        return _closed(out, interval, utcnow())[-limit:]

    def quotes(self, symbols: list[str]) -> dict[str, Quote]:
        out = {}
        for s in symbols:
            d = self.api.get_json("/api/v3/ticker/price", {"symbol": s}, use_cache=False)
            price = float(d.get("price") or 0)
            if price > 0:
                out[s] = Quote(mint=s, price_usd=price, liquidity_usd=1e12)
        return out

    def is_open(self, now: datetime | None = None) -> bool:
        return True

    def display(self, symbol: str) -> str:
        for q in ("USDT", "USDC", "FDUSD", "USD"):
            if symbol.endswith(q):
                return symbol[: -len(q)]
        return symbol

    def asset_class(self, symbol: str) -> str:
        return "crypto_major"


GOLD_ETFS = {"GLD", "IAU", "GLDM", "SGOL"}


class YahooBars:
    name = "yahoo"
    venue = "us_etf"

    def __init__(self, api: ApiClient):
        self.api = api
        self._session: tuple[float, float] | None = None  # (start, end) epoch of the current regular session

    def _chart(self, symbol: str, interval: str, rng: str, cache: bool = True) -> dict:
        d = self.api.get_json(f"/v8/finance/chart/{symbol}", {"interval": interval, "range": rng}, use_cache=cache)
        try:
            res = d["chart"]["result"][0]
        except (KeyError, IndexError, TypeError) as e:
            raise SourceError(f"yahoo chart {symbol}: unexpected payload") from e
        reg = (res.get("meta") or {}).get("currentTradingPeriod", {}).get("regular") or {}
        if reg.get("start") and reg.get("end"):
            self._session = (float(reg["start"]), float(reg["end"]))
        return res

    def bars(self, symbol: str, interval: str, limit: int) -> list[Bar]:
        res = self._chart(symbol, interval, _YAHOO_RANGE[interval])
        q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
        cols = [q.get(k) or [] for k in ("open", "high", "low", "close")]
        out = []
        for i, ts in enumerate(res.get("timestamp") or []):
            vals = [c[i] if i < len(c) else None for c in cols]
            if None in vals:  # Yahoo leaves gaps as null
                continue
            out.append(Bar(datetime.fromtimestamp(ts, timezone.utc), *(float(v) for v in vals)))
        return _closed(out, interval, utcnow())[-limit:]

    def quotes(self, symbols: list[str]) -> dict[str, Quote]:
        out = {}
        for s in symbols:
            meta = self._chart(s, "1d", "1d", cache=False).get("meta") or {}
            price = float(meta.get("regularMarketPrice") or 0)
            if price > 0:
                out[s] = Quote(mint=s, price_usd=price, liquidity_usd=1e12)
        return out

    def is_open(self, now: datetime | None = None) -> bool:
        if self._session is None:  # learn today's session from one cheap call
            self._chart("SPY", "1d", "1d")
        if self._session is None:
            return False
        t = (now or utcnow()).timestamp()
        start, end = self._session
        if t >= end:  # the cached session is over: refresh once (weekend/holiday -> next session, still closed)
            self._chart("SPY", "1d", "1d", cache=False)
            start, end = self._session
        return start <= t < end

    def display(self, symbol: str) -> str:
        return symbol

    def asset_class(self, symbol: str) -> str:
        return "gold" if symbol.upper() in GOLD_ETFS else "etf"


def build_bar_source(market: str, per_sec: float = 2.0) -> BarSource:
    if market == "crypto_majors":
        return BinanceBars(ApiClient(BINANCE_BASE, per_sec, cache_ttl_s=60))
    if market == "us_etf":
        return YahooBars(ApiClient(YAHOO_BASE, min(per_sec, 1.0), cache_ttl_s=60, headers=YAHOO_HEADERS))
    if market == "solana_majors":
        from .jupiter_majors import build_jupiter_majors

        return build_jupiter_majors()
    raise KeyError(f"unknown book market {market!r}; known: crypto_majors, solana_majors, us_etf")
