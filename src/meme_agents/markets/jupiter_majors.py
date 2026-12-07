"""Major tokens on Solana (cbBTC first), priced from real Jupiter quotes against USDC.

Signals come from the deep reference market (Binance BTCUSDT 1h bars); prices come from the token that would
actually be traded, through the route Jupiter would actually take:
- buy_price(sym, usd): USDC -> token quote for that size. Includes pool fees and price impact.
- quotes(): token -> USDC quote for a position-sized amount (marking and exits). Includes the same costs.
So the paper book only adds what a quote leaves out: Jupiter's platform fee and the network/priority fee.

Read-only market data: keyless Jupiter quote endpoint, no wallet, no signing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from ..http import ApiClient, SourceError
from ..models import Quote
from .bars import BINANCE_BASE, Bar, BinanceBars

JUPITER_QUOTE_BASE = "https://lite-api.jup.ag/swap/v1"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDC_DECIMALS = 6


@dataclass(frozen=True)
class Token:
    mint: str
    decimals: int
    signal_symbol: str  # Binance pair whose bars drive the strategy


TOKENS = {
    "cbBTC": Token("cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij", 8, "BTCUSDT"),
}


class JupiterMajors:
    name = "jupiter"
    venue = "solana"

    def __init__(self, jupiter: ApiClient, binance: BinanceBars, ref_size_usd: float = 300.0,
                 slippage_bps: int = 50):
        self.jup = jupiter
        self.binance = binance
        self.ref_size_usd = ref_size_usd
        self.slippage_bps = slippage_bps

    @staticmethod
    def token(sym: str) -> Token:
        if sym not in TOKENS:
            raise KeyError(f"unknown Solana major {sym!r}; known: {sorted(TOKENS)}")
        return TOKENS[sym]

    def _quote(self, input_mint: str, output_mint: str, amount: int) -> int:
        d = self.jup.get_json("/quote", {"inputMint": input_mint, "outputMint": output_mint, "amount": amount,
                                         "slippageBps": self.slippage_bps}, use_cache=False)
        try:
            out = int(d["outAmount"])
        except (KeyError, TypeError, ValueError) as e:
            raise SourceError(f"jupiter quote: unexpected payload {str(d)[:160]}") from e
        if out <= 0:
            raise SourceError("jupiter quote: zero output")
        return out

    # -- prices --------------------------------------------------------------
    def buy_price(self, sym: str, usd: float) -> float:
        """USDC per token when buying `usd` worth now (route costs included)."""
        t = self.token(sym)
        units_in = int(usd * 10**USDC_DECIMALS)
        tokens_out = self._quote(USDC_MINT, t.mint, units_in) / 10**t.decimals
        return usd / tokens_out

    def sell_price(self, sym: str, qty: float) -> float:
        """USDC per token when selling `qty` tokens now (route costs included)."""
        t = self.token(sym)
        usdc = self._quote(t.mint, USDC_MINT, int(qty * 10**t.decimals)) / 10**USDC_DECIMALS
        return usdc / qty

    def quotes(self, symbols: list[str]) -> dict[str, Quote]:
        out = {}
        for s in symbols:
            qty = self.ref_size_usd / self.buy_price(s, self.ref_size_usd)  # a position-sized amount
            out[s] = Quote(mint=s, price_usd=self.sell_price(s, qty), liquidity_usd=1e12)
        return out

    # -- signals ---------------------------------------------------------------
    def bars(self, symbol: str, interval: str, limit: int) -> list[Bar]:
        return self.binance.bars(self.token(symbol).signal_symbol, interval, limit)

    def is_open(self, now: datetime | None = None) -> bool:
        return True

    def display(self, symbol: str) -> str:
        return symbol

    def asset_class(self, symbol: str) -> str:
        return "crypto_major"


def build_jupiter_majors(per_sec: float = 1.0) -> JupiterMajors:
    return JupiterMajors(ApiClient(JUPITER_QUOTE_BASE, per_sec, max_retries=2),
                         BinanceBars(ApiClient(BINANCE_BASE, 2.0, cache_ttl_s=60)))
