"""Scanner agent: pulls every registered source, normalises, filters by config, emits candidates."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable

from ..config import ScannerConfig
from ..http import SourceError
from ..models import Candidate, utcnow
from .base import ScannerSource

log = logging.getLogger(__name__)


@dataclass
class ScanResult:
    candidates: list[Candidate] = field(default_factory=list)
    filtered: list[tuple[Candidate, str]] = field(default_factory=list)
    source_errors: dict[str, str] = field(default_factory=dict)


def volume_spike_ratio(c: Candidate) -> float | None:
    h1, h6 = c.volume_usd.get("h1", 0.0), c.volume_usd.get("h6", 0.0)
    if h6 <= 0 or h1 <= 0:
        return None
    return h1 / (h6 / 6)


class Scanner:
    name = "scanner"

    def __init__(
        self,
        sources: list[ScannerSource],
        cfg: ScannerConfig,
        last_seen: Callable[[str], datetime | None] = lambda mint: None,
        is_held: Callable[[str], bool] = lambda mint: False,
    ):
        self.sources = sources
        self.cfg = cfg
        self.last_seen = last_seen
        self.is_held = is_held

    def check(self, c: Candidate, now: datetime) -> tuple[bool, str]:
        cfg = self.cfg
        if c.chain != cfg.chain:
            return False, f"chain {c.chain} has no risk checker"
        if c.price_usd <= 0:
            return False, "no price"
        if c.liquidity_usd < cfg.min_liquidity_usd:
            return False, f"liquidity ${c.liquidity_usd:,.0f} < ${cfg.min_liquidity_usd:,.0f}"
        vol_h1 = c.volume_usd.get("h1", 0.0)
        if vol_h1 < cfg.min_volume_h1_usd:
            return False, f"h1 volume ${vol_h1:,.0f} < ${cfg.min_volume_h1_usd:,.0f}"
        if c.txns_h1 < cfg.min_txns_h1:
            return False, f"h1 txns {c.txns_h1} < {cfg.min_txns_h1}"
        age = c.age_minutes(now)
        if age is not None and age < cfg.min_age_minutes:
            return False, f"pool age {age:.0f}m < {cfg.min_age_minutes:.0f}m"
        is_new = age is not None and age <= cfg.max_age_minutes
        ratio = volume_spike_ratio(c)
        spiking = ratio is not None and ratio >= cfg.volume_spike_ratio
        c.signals = [s for s, on in (("new_pool", is_new), (f"volume_spike x{ratio:.1f}" if ratio else "", spiking)) if on]
        if cfg.require_new_or_spike and not (is_new or spiking):
            return False, "neither new nor volume spike"
        if self.is_held(c.mint):
            return False, "already holding"
        seen = self.last_seen(c.mint)
        if seen and now - seen < timedelta(minutes=cfg.candidate_cooldown_minutes):
            return False, "seen recently (cooldown)"
        return True, ""

    def scan(self, now: datetime | None = None) -> ScanResult:
        now = now or utcnow()
        res = ScanResult()
        by_mint: dict[str, Candidate] = {}
        for src in self.sources:
            try:
                items = src.fetch()
            except SourceError as e:
                log.warning("scanner source %s failed: %s", src.name, e)
                res.source_errors[src.name] = str(e)
                continue
            for c in items:
                prev = by_mint.get(c.mint)
                if prev is None or c.liquidity_usd > prev.liquidity_usd:
                    by_mint[c.mint] = c
        ranked = sorted(by_mint.values(), key=lambda c: c.volume_usd.get("h1", 0.0), reverse=True)
        for c in ranked:
            ok, why = self.check(c, now)
            if ok and len(res.candidates) < self.cfg.max_candidates_per_scan:
                res.candidates.append(c)
            elif not ok:
                res.filtered.append((c, why))
        return res
