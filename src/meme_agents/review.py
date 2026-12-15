"""Daily trade review by Claude: a written report for the owner, NEVER part of the trading decision path.

`python -m meme_agents review [--date YYYY-MM-DD] [--send] [--dry-run]`

- Collects one Asia/Bangkok day of trades from the SQLite log (main book, shadow books, market books): closed
  positions with entry/exit reasons and P/L, rejection counts, equity, kill switches, and the current rules.
- Sends that to Claude Opus 5.5 through OpenRouter (anthropic/claude-opus-5.5 by default) and saves the answer
  to reports/review-<date>.md;
  --send also delivers it through the alert channels (email/LINE/webhook).
- It only reads the DB. It never edits config.yaml, never places or closes orders, and its output is not read
  by any agent. Suggestions are hypotheses for the owner to test with shadows / replay.

What is sent: trade data only (symbols, public token addresses, prices, P/L, reasons, rule numbers). Never
.env values, keys, the wallet address or RPC URLs. OPENROUTER_API_KEY comes from .env and is never logged.
The data passes through OpenRouter to the model provider.
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from .config import TZ, RiskConfig
from .db import Database
from .http import ApiClient, SourceError, redact
from .replay import EXIT_KEYS

log = logging.getLogger(__name__)

DEFAULT_MODEL = "anthropic/claude-opus-5.5"  # OpenRouter id
OPENROUTER_BASE = "https://openrouter.ai/api/v1"
MAX_TRADES_PER_BOOK = 150  # keeps the request small (and cheap) on busy days

SYSTEM_PROMPT = """You review one day of an automated trading bot's results for its owner, who reads Thai.

The bot trades Solana meme coins (main book, paper or live) and also runs paper-only books:
- "shadow:<name>": the same meme candidates under alternative rules (A/B tests of the main rules)
- "book:<name>": other markets (BTC/ETH, gold, ETFs) with a trend-following strategy on 1h bars
All money in "paper" and "shadow:"/"book:" books is demo money.
A trade with "excluded_bad_data" was set aside by the owner (e.g. filled at a fake price): it is not in
wins or realized_pnl, and equity still includes it. Do not judge rules by it.

Write the review in Thai, in Markdown, at most about 600 words, with these sections:
1. สรุปวันนี้: P/L and win rate per book in one short table, and one sentence on the day.
2. อะไรได้ผล / อะไรไม่ได้ผล: concrete patterns from the trades (exit reasons, hold times, entry signals,
   repeated tokens, liquidity/age), citing the trades that show them.
3. เทียบกฎ: what the shadow and market books say compared with the main book.
4. สมมติฐานที่ควรทดสอบ: at most 3 ideas, each phrased as a test (give the exact config keys and values),
   never as a change to apply directly. Pick the right tool, see "tools" in the data:
   - `replay` can ONLY vary exit rules (tools.replay_keys) and ONLY for positions that have recorded price
     ticks (tools.ticks_recorded_since). It cannot test entry, scanner, Rug Check or sizing rules.
   - Entry / scanner / Rug Check / sizing rules can only be tested with a shadow book:
     `shadows: <name>: {<overrides>}` in config.yaml. Check rules.shadows first: an existing shadow may
     already be testing the idea; say so instead of proposing it again.
5. ข้อควรระวัง: anything that looks wrong (data gaps, a kill switch, unusual losses).

Books whose data has "side": "short" are PAPER SHORTS: their stored entry/exit/last prices are MIRROR prices
(2 x entry - real price - borrow fee), so a falling market shows as a rising mirror price. Their P/L is correct
as stated; real prices are in the trade's signal facts (real_entry_price). Read them as shorts, not as longs.

Rules change over time. rules_history lists when each rule set took effect (recorded at each bot start
since recording began). Judge every trade by the rules in force when it was OPENED. A trade opened before the
first rules_history entry ran under unknown, possibly older rules: never call it a bug or a mismatch with the
current rules; at most note that it predates the recorded history.

Be honest about sample size: with only a few trades, say a pattern is not yet evidence. Do not give
financial advice or tell the owner to put in more money; the owner decides everything. Only use numbers that
appear in the data."""


def bangkok_day_bounds(day: date) -> tuple[str, str]:
    start = datetime.combine(day, time.min, TZ)
    return start.isoformat(), (start + timedelta(days=1)).isoformat()


def _iso_utc(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _in_window(ts: str | None, start: datetime, end: datetime) -> bool:
    return bool(ts) and start <= _iso_utc(ts) < end


def collect(db: Database, cfg: RiskConfig, day: date, main_mode: str) -> dict[str, Any]:
    """Everything the reviewer sees, as plain JSON-able data. Read-only."""
    s, e = bangkok_day_bounds(day)
    start, end = datetime.fromisoformat(s), datetime.fromisoformat(e)
    modes = [main_mode] + [f"shadow:{n}" for n in cfg.shadows] + [f"book:{n}" for n in cfg.books]
    books = {}
    for mode in modes:
        closed = [p for p in db.closed_positions(mode) if _in_window(p["closed_at"], start, end)]
        closed.sort(key=lambda p: p["closed_at"])
        reasons = {}
        if closed:
            ids = [p["trade_id"] for p in closed]
            marks = ",".join("?" * len(ids))
            for t in db.query("SELECT id, reason_text, candidate_json, excluded_reason FROM trades "
                              f"WHERE id IN ({marks})", tuple(ids)):
                reasons[t["id"]] = t
        trades = []
        for p in closed[-MAX_TRADES_PER_BOOK:]:
            t = reasons.get(p["trade_id"]) or {}
            cand = _candidate_brief(t.get("candidate_json"))
            held = (_iso_utc(p["closed_at"]) - _iso_utc(p["opened_at"])).total_seconds() / 60
            trades.append({
                "symbol": p["symbol"], "token": p["mint"], "asset_class": p.get("asset_class"),
                "opened_at": p["opened_at"], "closed_at": p["closed_at"], "held_minutes": round(held, 1),
                "entry_price": p["entry_price"], "exit_price": p.get("exit_price"), "cost": round(p["cost"] or 0, 4),
                "pnl": round(p["pnl"] or 0, 4), "pnl_pct": round((p["pnl"] or 0) / p["cost"] * 100, 2) if p["cost"] else None,
                "high_water_pct": round((p["high_water"] / p["entry_price"] - 1) * 100, 2) if p["entry_price"] else None,
                "exit_reason": p["close_reason"], "entry_reason": t.get("reason_text"), "candidate": cand,
                **({"excluded_bad_data": t["excluded_reason"]} if t.get("excluded_reason") else {}),
            })
        snaps = db.query("SELECT ts, equity FROM equity_snapshots WHERE mode=? AND ts>=? AND ts<? ORDER BY id",
                         (mode, _utc(start), _utc(end)))  # stored as UTC ISO strings: same-offset string compare
        open_now = db.open_positions(mode)
        rejected = db.query("SELECT reject_reason, COUNT(*) AS n FROM trades WHERE mode=? AND state='REJECTED' "
                            "AND created_at>=? AND created_at<? GROUP BY reject_reason ORDER BY n DESC LIMIT 8",
                            (mode, _utc(start), _utc(end)))
        counted = [t for t in trades if "excluded_bad_data" not in t]  # owner-excluded: shown, never counted
        wins = sum(1 for t in counted if t["pnl"] > 0)
        books[mode] = {
            "side": (cfg.books.get(mode[5:], {}) or {}).get("side", "long") if mode.startswith("book:") else "long",
            "closed_trades": len(closed),
            "trades_shown": len(trades),
            "wins": wins,
            "realized_pnl": round(sum(t["pnl"] for t in counted), 4),
            "excluded_trades": len(trades) - len(counted),
            "equity_day_start": snaps[0]["equity"] if snaps else None,
            "equity_day_end": snaps[-1]["equity"] if snaps else None,
            "open_positions_now": [{"symbol": p.symbol, "entry_price": p.entry_price, "last_price": p.last_price,
                                    "opened_at": p.opened_at.isoformat()} for p in open_now],
            "kill_switch": bool(db.get(f"kill_switch:{mode}")),
            "top_reject_reasons": [{"reason": redact(r["reject_reason"] or "?")[:160], "n": r["n"]} for r in rejected],
            "trades": trades,
        }
    first_tick = db.query("SELECT MIN(ts) AS ts FROM price_ticks")
    return {
        "date_bangkok": day.isoformat(),
        "main_mode": main_mode,
        "rules": _rules(cfg),
        "rules_history": rules_history(db, until=end),
        "tools": {"replay_keys": list(EXIT_KEYS),
                  "ticks_recorded_since": first_tick[0]["ts"] if first_tick else None},
        "books": books,
    }


# -- rules history ------------------------------------------------------------
RULES_KEY = "rules_history"


def _flatten(d: Any, prefix: str = "") -> dict[str, Any]:
    if not isinstance(d, dict):
        return {prefix: d}
    out: dict[str, Any] = {}
    for k, v in d.items():
        out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    return out


def record_rules(db: Database, cfg: RiskConfig, now: datetime | None = None) -> bool:
    """Called at every process start: append the trading rules if they differ from the last recorded set."""
    from .models import utcnow

    flat = _flatten(json.loads(json.dumps(_rules(cfg), default=str)))
    hist = db.get(RULES_KEY) or []
    if hist and hist[-1]["rules"] == flat:
        return False
    hist.append({"since": (now or utcnow()).isoformat(), "rules": flat})
    db.set(RULES_KEY, hist[-50:])
    return True


def rules_history(db: Database, until: datetime) -> list[dict[str, Any]]:
    """Each recorded rule change up to `until`, as the keys that changed (the first entry: 'first recorded')."""
    out, prev = [], None
    for h in db.get(RULES_KEY) or []:
        if datetime.fromisoformat(h["since"]) >= until:
            break
        if prev is None:
            out.append({"since": h["since"], "note": "first recorded rule set (= current rules unless changed below)"})
        else:
            keys = sorted(set(prev) | set(h["rules"]))
            out.append({"since": h["since"], "changed": {k: [prev.get(k), h["rules"].get(k)] for k in keys
                                                          if prev.get(k) != h["rules"].get(k)}})
        prev = h["rules"]
    return out[-10:]


def _utc(d: datetime) -> str:
    from datetime import timezone

    return d.astimezone(timezone.utc).isoformat()


def _candidate_brief(raw: str | None) -> dict | None:
    try:
        c = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return None
    keep = ("source", "liquidity_usd", "volume_usd", "txns_h1", "pool_created_at", "signals", "signal")
    return {k: c[k] for k in keep if k in c} or None


def _rules(cfg: RiskConfig) -> dict[str, Any]:
    """Trading rules only; the live/alerts/rate-limit sections hold no secrets but are not relevant."""
    exits = ("stop_loss_pct", "take_profit_pct", "trailing_stop_pct", "trailing_activate_pct", "trailing_floor_pct",
             "max_hold_minutes", "max_position_pct", "max_open_positions", "daily_loss_kill_switch_pct",
             "total_loss_kill_switch_pct")
    return {
        "main": {k: getattr(cfg, k) for k in exits},
        "scanner": cfg.scanner.model_dump(exclude={"sources", "dexscreener_queries"}),
        "rugcheck": cfg.rugcheck.model_dump(),
        "paper_costs": cfg.paper.model_dump(),
        "shadows": cfg.shadows,
        "books": cfg.books,
    }


def openrouter_client(api_key: str, transport=None) -> ApiClient:
    # one retry only: a POST that failed after the model ran could otherwise be billed twice
    return ApiClient(OPENROUTER_BASE, per_second=1, headers={"Authorization": f"Bearer {api_key}"},
                     max_retries=1, timeout_s=300, transport=transport)


def ask_claude(api: ApiClient, data: dict[str, Any], model: str = DEFAULT_MODEL) -> tuple[str, dict[str, Any]]:
    """One OpenRouter chat-completions request. Returns (markdown, usage). Raises SourceError on failure."""
    resp = api.post_json("/chat/completions", {
        "model": model,
        "max_tokens": 16000,
        "reasoning": {"effort": "high"},  # OpenRouter's unified reasoning control
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "Trading data for the day (JSON):\n\n" + json.dumps(data, default=str)},
        ],
    })
    try:
        choice = resp["choices"][0]
        text = (choice["message"].get("content") or "").strip()
    except (KeyError, IndexError, TypeError) as e:
        raise SourceError(f"openrouter: unexpected response {str(resp)[:200]}") from e
    u = resp.get("usage") or {}
    finish = choice.get("finish_reason")
    usage = {"model": resp.get("model", model), "input_tokens": u.get("prompt_tokens"),
             "output_tokens": u.get("completion_tokens"), "stop_reason": finish}
    if finish in ("content_filter", "refusal"):
        return f"(the model declined to write this review: {finish})", usage
    if finish == "length":
        text += "\n\n(review cut off at the output limit)"
    return text or "(empty review)", usage


def write_review(text: str, day: date, reports_dir: Path, usage: dict[str, Any]) -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / f"review-{day.isoformat()}.md"
    footer = (f"\n\n---\n_Claude review via OpenRouter ({usage.get('model')}), {usage.get('input_tokens')} in / "
              f"{usage.get('output_tokens')} out tokens. Read-only: it does not change rules or trades._\n")
    path.write_text(f"# Daily review {day.isoformat()} (Asia/Bangkok)\n\n{text}{footer}", encoding="utf-8")
    return path


def yesterday_bangkok(now: datetime | None = None) -> date:
    from .models import utcnow

    return (now or utcnow()).astimezone(TZ).date() - timedelta(days=1)
