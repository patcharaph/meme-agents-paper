"""Config versioning (#25): every trade records the version of the trading rules it was made under.

A version is a short hash of the rules that decide one portfolio's trades (entries, exits, sizing, paper costs).
Plumbing (alerts, rate limits, the live section, intervals that only pace the loop) and other portfolios
(shadows, books) are left out, so changing a shadow does not change the main bot's version. Each version's full
rule set is kept in kv `config_versions`, so any trade can be traced back to the exact rules it ran with.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from .config import RiskConfig
from .db import Database
from .models import utcnow

KV_KEY = "config_versions"
NOT_RULES = {"mode", "market", "live", "alerts", "rate_limits", "shadows", "books", "scan_interval_s",
             "watch_after_close_minutes"}
SCANNER_NOT_RULES = {"sources", "dexscreener_queries"}


def trading_rules(cfg: RiskConfig) -> dict[str, Any]:
    data = cfg.model_dump(mode="json", exclude=NOT_RULES)
    if data.get("entry_confirm") is None:  # added later: unset must not change existing versions
        data.pop("entry_confirm", None)
    if isinstance(data.get("scanner"), dict):
        data["scanner"] = {k: v for k, v in data["scanner"].items() if k not in SCANNER_NOT_RULES}
    return data


def config_version(cfg: RiskConfig) -> str:
    blob = json.dumps(trading_rules(cfg), sort_keys=True, separators=(",", ":"), default=str)
    return "c" + hashlib.sha256(blob.encode()).hexdigest()[:8]


def register(db: Database, cfg: RiskConfig, portfolio: str) -> str:
    """Return the version for cfg and store its rules the first time it is seen. Never raises into trading."""
    ver = config_version(cfg)
    try:
        known = db.get(KV_KEY) or {}
        entry = known.get(ver)
        if entry is None:
            known[ver] = {"first_seen": utcnow().isoformat(), "portfolios": [portfolio], "rules": trading_rules(cfg)}
            db.set(KV_KEY, known)
        elif portfolio not in entry.get("portfolios", []):
            entry.setdefault("portfolios", []).append(portfolio)
            db.set(KV_KEY, known)
    except Exception:  # noqa: BLE001 - the version on the trade is what matters; the registry is best effort
        pass
    return ver


def rules_of(db: Database, version: str) -> dict[str, Any] | None:
    entry = (db.get(KV_KEY) or {}).get(version)
    return entry["rules"] if entry else None
