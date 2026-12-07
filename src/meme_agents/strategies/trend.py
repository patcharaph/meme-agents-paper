"""Trend-following entry for liquid assets (BTC/ETH, gold, ETFs), on closed bars only.

Enter when all hold on the last closed bar:
  - fast EMA above slow EMA (uptrend)
  - close above the slow EMA
  - close at or above the highest high of the previous `breakout_bars` bars (a fresh breakout)
Exit (besides the shared SL / trailing / timeout rules): the last closed bar closes below the slow EMA.

side="short" mirrors both: enter on fast EMA below slow EMA, close below the slow EMA and close at or below the
lowest low of the previous `breakout_bars` bars; exit when a close comes back above the slow EMA.

Deliberately simple and rule-based: no parameter search, no prediction. It is a paper baseline to learn
whether these markets are worth a live venue at all.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from ..markets.bars import INTERVAL_S, Bar


class TrendConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    interval: str = "1h"
    fast_ema: int = 20
    slow_ema: int = 50
    breakout_bars: int = 24
    exit_on_trend_break: bool = True

    def model_post_init(self, _ctx) -> None:
        if self.interval not in INTERVAL_S:
            raise ValueError(f"interval {self.interval!r} not in {sorted(INTERVAL_S)}")
        if not 1 < self.fast_ema < self.slow_ema:
            raise ValueError("need 1 < fast_ema < slow_ema")

    @property
    def bars_needed(self) -> int:
        return max(self.slow_ema * 3, self.breakout_bars + 1)


def ema(values: list[float], n: int) -> float:
    k = 2 / (n + 1)
    e = sum(values[:n]) / n
    for v in values[n:]:
        e = v * k + e * (1 - k)
    return e


def entry_signal(bars: list[Bar], cfg: TrendConfig, side: str = "long") -> tuple[bool, dict]:
    if len(bars) < cfg.bars_needed:
        return False, {"reason": f"only {len(bars)} bars, need {cfg.bars_needed}"}
    closes = [b.close for b in bars]
    fast, slow = ema(closes, cfg.fast_ema), ema(closes, cfg.slow_ema)
    last = bars[-1]
    prior = bars[-cfg.breakout_bars - 1:-1]
    facts = {"side": side, "close": last.close, "ema_fast": round(fast, 6), "ema_slow": round(slow, 6),
             "bar": last.ts.isoformat()}
    if side == "short":
        level = min(b.low for b in prior)
        ok = fast < slow and last.close < slow and last.close <= level
        why = f"breakdown: close {last.close:g} <= {cfg.breakout_bars}-bar low {level:g}, EMA{cfg.fast_ema} < EMA{cfg.slow_ema}"
    else:
        level = max(b.high for b in prior)
        ok = fast > slow and last.close > slow and last.close >= level
        why = f"breakout: close {last.close:g} >= {cfg.breakout_bars}-bar high {level:g}, EMA{cfg.fast_ema} > EMA{cfg.slow_ema}"
    facts["breakout_level"] = level
    facts["reason"] = (("SHORT " if side == "short" else "") + why) if ok else "no signal"
    return ok, facts


def trend_broken(bars: list[Bar], cfg: TrendConfig, side: str = "long") -> bool:
    if not cfg.exit_on_trend_break or len(bars) < cfg.slow_ema:
        return False
    slow = ema([b.close for b in bars], cfg.slow_ema)
    return bars[-1].close > slow if side == "short" else bars[-1].close < slow
