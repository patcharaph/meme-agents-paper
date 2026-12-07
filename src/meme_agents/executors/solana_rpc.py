"""Minimal Solana JSON-RPC client (URL is configurable; no provider is hard-coded)."""

from __future__ import annotations

import itertools
import time
from typing import Any, Callable

import httpx

from ..http import SourceError, redact

LAMPORTS_PER_SOL = 1_000_000_000


class SolanaRpc:
    def __init__(self, url: str, transport: httpx.BaseTransport | None = None, timeout_s: float = 20,
                 sleep: Callable[[float], None] = time.sleep):
        self._client = httpx.Client(timeout=timeout_s, transport=transport)
        self.url = url
        self._ids = itertools.count(1)
        self._sleep = sleep

    def call(self, method: str, params: list[Any]) -> Any:
        last = ""
        for attempt in range(3):
            try:
                r = self._client.post(self.url, json={"jsonrpc": "2.0", "id": next(self._ids), "method": method,
                                                      "params": params})
                if r.status_code == 429 or r.status_code >= 500:
                    last = f"HTTP {r.status_code}"
                else:
                    r.raise_for_status()
                    body = r.json()
                    if "error" in body:
                        raise SourceError(f"rpc {method}: {body['error']}")
                    return body["result"]
            except httpx.HTTPError as e:
                last = redact(e)
            self._sleep(1.5 * (attempt + 1))
        raise SourceError(f"rpc {method} failed: {last}")

    def get_balance_lamports(self, pubkey: str) -> int:
        return int(self.call("getBalance", [pubkey, {"commitment": "confirmed"}])["value"])

    def get_token_balance(self, owner: str, mint: str) -> tuple[int, int]:
        """(raw amount, decimals) summed over the owner's token accounts for this mint."""
        res = self.call("getTokenAccountsByOwner", [owner, {"mint": mint},
                                                    {"encoding": "jsonParsed", "commitment": "confirmed"}])
        raw, decimals = 0, 0
        for acc in res.get("value", []):
            ta = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
            raw += int(ta["amount"])
            decimals = int(ta["decimals"])
        return raw, decimals

    def token_accounts(self, owner: str, mint: str) -> list[dict]:
        """Every token account the owner has for this mint: address, owning program, raw amount, lamports."""
        res = self.call("getTokenAccountsByOwner", [owner, {"mint": mint},
                                                    {"encoding": "jsonParsed", "commitment": "confirmed"}])
        out = []
        for acc in res.get("value", []):
            a = acc["account"]
            out.append({"address": acc["pubkey"], "program": a["owner"], "lamports": int(a.get("lamports") or 0),
                        "amount": int(a["data"]["parsed"]["info"]["tokenAmount"]["amount"])})
        return out

    def latest_blockhash(self) -> tuple[str, int]:
        v = self.call("getLatestBlockhash", [{"commitment": "confirmed"}])["value"]
        return v["blockhash"], int(v["lastValidBlockHeight"])

    def send_transaction(self, signed_tx_b64: str) -> str:
        return str(self.call("sendTransaction", [signed_tx_b64, {"encoding": "base64", "maxRetries": 3,
                                                                 "preflightCommitment": "confirmed"}]))

    def get_mint_decimals(self, mint: str) -> int:
        return int(self.call("getTokenSupply", [mint])["value"]["decimals"])

    def signature_status(self, signature: str) -> dict | None:
        res = self.call("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}])
        return (res.get("value") or [None])[0]

    def get_block_height(self) -> int:
        return int(self.call("getBlockHeight", [{"commitment": "confirmed"}]))

    def simulate(self, signed_tx_b64: str) -> object | None:
        """Returns the simulation error (None = would succeed). Raises SourceError if RPC is unavailable."""
        res = self.call("simulateTransaction", [signed_tx_b64, {
            "encoding": "base64", "sigVerify": False, "replaceRecentBlockhash": False, "commitment": "confirmed"}])
        return (res.get("value") or {}).get("err")
