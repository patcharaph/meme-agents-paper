"""Rug Check agent: rule-based filter over RugCheck.xyz reports.

Passing this filter does NOT mean a token is safe. RugCheck misses scams; memecoins can go to zero.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..config import RugCheckConfig
from ..http import ApiClient
from ..models import Candidate

RUGCHECK_BASE = "https://api.rugcheck.xyz"
SAFE_HOLDER_TYPES = {"AMM", "LOCKER"}  # pools/lockers are not "whales"


@dataclass
class RugVerdict:
    passed: bool
    reasons: list[str] = field(default_factory=list)
    facts: dict[str, Any] = field(default_factory=dict)


class RugCheckClient:
    def __init__(self, client: ApiClient):
        self.client = client

    def report(self, mint: str) -> dict:
        return self.client.get_json(f"/v1/tokens/{mint}/report")


REQUIRED_KEYS = ("mintAuthority", "freezeAuthority")  # present-but-null means revoked; absent means unknown


def structural_problems(report: object) -> list[str]:
    """A report we cannot read fully is a reject, never a pass."""
    if not isinstance(report, dict):
        return ["report is not a JSON object"]
    p = [f"report missing '{k}'" for k in REQUIRED_KEYS if k not in report]
    holders = report.get("topHolders")
    if not isinstance(holders, list) or not holders:
        p.append("report has no topHolders")
    return p


def evaluate_report(report: dict, cfg: RugCheckConfig) -> RugVerdict:
    broken = structural_problems(report)
    if broken:
        return RugVerdict(passed=False, reasons=broken, facts={"malformed_report": True})
    reasons: list[str] = []
    known = report.get("knownAccounts") or {}

    def is_known_safe(h: dict) -> bool:
        for addr in (h.get("address"), h.get("owner")):
            if addr and (known.get(addr) or {}).get("type") in SAFE_HOLDER_TYPES:
                return True
        return False

    holders = [h for h in (report.get("topHolders") or []) if not is_known_safe(h)]
    pcts = sorted((float(h.get("pct") or 0) for h in holders), reverse=True)
    top1 = pcts[0] if pcts else 0.0
    top10 = sum(pcts[:10])
    score_n = report.get("score_normalised")
    liq = float(report.get("totalMarketLiquidity") or 0)
    dangers = [r.get("name", "?") for r in (report.get("risks") or []) if r.get("level") == "danger"]
    lp_locked = _lp_locked_pct(report)

    facts = {
        "score_normalised": score_n,
        "mint_authority": report.get("mintAuthority"),
        "freeze_authority": report.get("freezeAuthority"),
        "rugged": bool(report.get("rugged")),
        "liquidity_usd": round(liq, 2),
        "top1_holder_pct": round(top1, 2),
        "top10_holders_pct": round(top10, 2),
        "danger_risks": dangers,
        "lp_locked_pct": lp_locked,
    }

    if score_n is None:
        reasons.append("report has no score")
    elif float(score_n) > cfg.max_score_normalised:
        reasons.append(f"risk score {score_n} > {cfg.max_score_normalised}")
    if cfg.reject_mint_authority and report.get("mintAuthority"):
        reasons.append("mint authority not revoked")
    if cfg.reject_freeze_authority and report.get("freezeAuthority"):
        reasons.append("freeze authority not revoked")
    if cfg.reject_rugged and report.get("rugged"):
        reasons.append("flagged as rugged")
    if cfg.reject_danger_risks and dangers:
        reasons.append("danger risks: " + ", ".join(dangers))
    if liq < cfg.min_liquidity_usd:
        reasons.append(f"market liquidity ${liq:,.0f} < ${cfg.min_liquidity_usd:,.0f}")
    if top1 > cfg.max_single_holder_pct:
        reasons.append(f"top holder {top1:.1f}% > {cfg.max_single_holder_pct}%")
    if top10 > cfg.max_top10_holders_pct:
        reasons.append(f"top-10 holders {top10:.1f}% > {cfg.max_top10_holders_pct}%")
    if cfg.min_lp_locked_pct > 0 and (lp_locked is None or lp_locked < cfg.min_lp_locked_pct):
        reasons.append(f"LP locked {lp_locked}% < {cfg.min_lp_locked_pct}%")

    return RugVerdict(passed=not reasons, reasons=reasons, facts=facts)


def _lp_locked_pct(report: dict) -> float | None:
    if report.get("lpLockedPct") is not None:
        return round(float(report["lpLockedPct"]), 2)
    vals = [float((m.get("lp") or {}).get("lpLockedPct")) for m in (report.get("markets") or [])
            if (m.get("lp") or {}).get("lpLockedPct") is not None]
    return round(max(vals), 2) if vals else None


class RugCheckAgent:
    name = "rug_check"

    def __init__(self, client: RugCheckClient, cfg: RugCheckConfig):
        self.client = client
        self.cfg = cfg

    def check(self, c: Candidate) -> RugVerdict:
        """Raises http.SourceError if RugCheck is unavailable: the caller must NOT trade without a report."""
        return evaluate_report(self.client.report(c.mint), self.cfg)
