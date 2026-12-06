"""ReasonWriter: turns logged FACTS into readable text. It never decides anything.

Default is a deterministic mock (no network, zero cost). An OpenRouter-backed writer can be enabled via env;
any failure falls back to the mock. The facts are stored alongside the text, so the text can be audited.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol

import httpx

log = logging.getLogger(__name__)


class ReasonWriter(Protocol):
    def write(self, kind: str, facts: dict[str, Any]) -> str: ...


def _fmt(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:.6g}"
    return str(v)


class MockReasonWriter:
    def write(self, kind: str, facts: dict[str, Any]) -> str:
        sym = facts.get("symbol", facts.get("mint", "?"))
        if kind == "candidate":
            return f"Scanner picked {sym} from {facts.get('source')}: signals {facts.get('signals')}, " \
                   f"liquidity ${_fmt(facts.get('liquidity_usd'))}, 1h volume ${_fmt(facts.get('volume_h1'))}."
        if kind == "rug_reject":
            return f"Rug Check rejected {sym}: " + "; ".join(facts.get("reasons", [])) + "."
        if kind == "rug_pass":
            return f"Rug Check passed {sym} (score {facts.get('score_normalised')}). Passing is not a safety guarantee."
        if kind == "size_reject":
            return f"Sizer declined {sym}: {facts.get('reason')}."
        if kind == "open":
            return f"Opened {sym}: spent {_fmt(facts.get('size'))} {facts.get('currency')} at {_fmt(facts.get('fill_price'))} " \
                   f"(ref {_fmt(facts.get('ref_price'))}, slippage {_fmt(facts.get('slippage_pct'))}%, fee {_fmt(facts.get('fee'))})."
        if kind == "open_reject":
            return f"Executor refused to open {sym}: {facts.get('error')}."
        if kind == "close":
            return f"Closed {sym} on {facts.get('reason')}: exit {_fmt(facts.get('fill_price'))} vs entry " \
                   f"{_fmt(facts.get('entry_price'))}, PnL {_fmt(facts.get('pnl'))} {facts.get('currency')}."
        if kind == "close_reject":
            return f"Executor refused to close {sym} ({facts.get('reason')}): {facts.get('error')}. Will retry."
        return f"{kind}: " + ", ".join(f"{k}={_fmt(v)}" for k, v in facts.items())


class OpenRouterReasonWriter:
    """Cheap LLM paraphrase of the facts. Falls back to the mock on any error."""

    def __init__(self, api_key: str, model: str, timeout_s: float = 10):
        self.api_key = api_key
        self.model = model
        self.timeout_s = timeout_s
        self.fallback = MockReasonWriter()

    def write(self, kind: str, facts: dict[str, Any]) -> str:
        base = self.fallback.write(kind, facts)
        try:
            r = httpx.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json={
                    "model": self.model,
                    "max_tokens": 120,
                    "messages": [
                        {"role": "system", "content": "Rewrite the trading log line in one plain sentence. "
                         "Use only the given facts and numbers. Never add predictions, advice, or new numbers."},
                        {"role": "user", "content": base + "\nFacts: " + json.dumps(facts, default=str)},
                    ],
                },
                timeout=self.timeout_s,
            )
            r.raise_for_status()
            text = r.json()["choices"][0]["message"]["content"].strip()
            return text or base
        except Exception as e:  # noqa: BLE001 - reasons are cosmetic; never break the pipeline
            log.info("reason writer fallback: %s", e)
            return base
