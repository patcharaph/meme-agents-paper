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
        last_stopped: Callable[[str], datetime | None] = lambda mint: None,
    ):
        self.sources = sources
        self.cfg = cfg
        self.last_seen = last_seen
        self.is_held = is_held
        self.last_stopped = last_stopped

    def check(self, c: Candidate, now: datetime) -> tuple[bool, str]:
        cfg = self.cfg
        if c.chain != cfg.chain:
            return False, f"chain {c.chain} has no risk checker"
        if c.price_usd <= 0:
            return False, "no price"
        if cfg.allowed_quote_mints and c.quote_mint not in cfg.allowed_quote_mints:
            return False, f"pool quoted in {c.quote_mint or 'an unknown token'}, not an allowed quote token"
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
        # old pools need a bigger spike: in paper, old pools on a x2.0-2.3 spike lost on every trade
        need = cfg.volume_spike_ratio if is_new else max(cfg.volume_spike_ratio, cfg.old_pool_min_spike_ratio)
        spiking = ratio is not None and ratio >= need
        c.signals = [s for s, on in (("new_pool", is_new), (f"volume_spike x{ratio:.1f}" if ratio else "", spiking)) if on]
        if cfg.require_new_or_spike and not (is_new or spiking):
            if ratio is not None and ratio >= cfg.volume_spike_ratio:
                return False, f"old pool spike x{ratio:.1f} < x{need:.1f}"
            return False, "neither new nor volume spike"
        if is_new and not spiking:
            why = self._new_pool_filter(c)
            if why:
                return False, why
        if self.is_held(c.mint):
            return False, "already holding"
        seen = self.last_seen(c.mint)
        if seen and now - seen < timedelta(minutes=cfg.candidate_cooldown_minutes):
            return False, "seen recently (cooldown)"
        stopped = self.last_stopped(c.mint) if cfg.stop_loss_cooldown_minutes else None
        if stopped and now - stopped < timedelta(minutes=cfg.stop_loss_cooldown_minutes):
            return False, "stopped out recently (stop-loss cooldown)"
        return True, ""

    def _new_pool_filter(self, c: Candidate) -> str:
        """Extra checks for a new_pool-only entry (#36 shadow `pace`). Returns why it fails, or ""."""
        cfg = self.cfg
        if cfg.new_pool_mint_suffix and not c.mint.endswith(cfg.new_pool_mint_suffix):
            return f"new pool: mint does not end in {cfg.new_pool_mint_suffix!r}"
        if cfg.new_pool_min_m5_pace is not None:
            m5, h1 = c.volume_usd.get("m5"), c.volume_usd.get("h1", 0.0)
            if m5 is None or not h1:
                return "new pool: no 5m volume for pace"
            pace = m5 * 12 / h1
            if pace < cfg.new_pool_min_m5_pace:
                return f"new pool: 5m pace x{pace:.2f} < x{cfg.new_pool_min_m5_pace:.2f} of 1h"
        return ""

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
