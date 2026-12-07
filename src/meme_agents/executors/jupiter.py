"""Jupiter Swap API v2 (Meta-Aggregator): GET /order -> sign -> POST /execute.

Jupiter's /execute broadcasts, sets priority fees (unless priorityFeeLamports is given) and polls for
confirmation. We still confirm independently via our own RPC before recording a fill.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any

from solders.keypair import Keypair
from solders.message import to_bytes_versioned
from solders.transaction import VersionedTransaction

from ..http import ApiClient

# /execute codes worth a fresh order + re-sign (transaction did not land / expired / stale quote)
RETRYABLE_EXECUTE_CODES = {-1, -1000, -1004, -1005, -2000, -2003}


@dataclass
class JupiterOrder:
    raw: dict[str, Any]

    @property
    def transaction(self) -> str | None:
        return self.raw.get("transaction") or None

    @property
    def request_id(self) -> str:
        return self.raw.get("requestId", "")

    @property
    def in_amount(self) -> int:
        return int(self.raw.get("inAmount") or 0)

    @property
    def out_amount(self) -> int:
        return int(self.raw.get("outAmount") or 0)

    @property
    def price_impact_pct(self) -> float | None:
        """Percent points (e.g. -0.1 means -0.1%)."""
        v = self.raw.get("priceImpact")
        if v is None and self.raw.get("priceImpactPct") is not None:  # deprecated fraction string
            return float(self.raw["priceImpactPct"]) * 100
        return float(v) if v is not None else None

    @property
    def last_valid_block_height(self) -> int | None:
        v = self.raw.get("lastValidBlockHeight")
        try:
            return int(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None

    @property
    def priority_fee_lamports(self) -> int:
        return int(self.raw.get("prioritizationFeeLamports") or 0)

    @property
    def fee_lamports(self) -> int:
        """Network costs the taker pays: signature + priority/tips + rent (e.g. a new token account)."""
        r = self.raw
        total = int(r.get("prioritizationFeeLamports") or 0) + int(r.get("rentFeeLamports") or 0)
        if r.get("signatureFeePayer") in (None, r.get("taker")):
            total += int(r.get("signatureFeeLamports") or 0)
        return total

    def validation_problems(self, amount: int, taker: str) -> list[str]:
        p = []
        if not self.transaction:
            p.append(f"no transaction: {self.error}")
        # We must be the fee payer: it owns signature slot 0, i.e. the transaction id we track before sending.
        # Gasless/RFQ orders have someone else in slot 0, so we could not know the id and would re-buy blindly.
        fee_payer = self.raw.get("signatureFeePayer")
        if fee_payer is not None and fee_payer != taker:
            p.append(f"signatureFeePayer {fee_payer} is not our wallet (gasless/RFQ order)")
        if self.raw.get("gasless"):
            p.append("gasless order")
        if self.transaction:
            try:
                payer = str(VersionedTransaction.from_bytes(base64.b64decode(self.transaction)).message.account_keys[0])
            except Exception as e:  # noqa: BLE001
                p.append(f"cannot decode transaction: {e}")
            else:
                if payer != taker:
                    p.append(f"transaction fee payer {payer} is not our wallet")
        if not self.request_id:
            p.append("empty requestId")
        if self.in_amount != amount:
            p.append(f"inAmount {self.in_amount} != requested {amount}")
        if self.out_amount <= 0:
            p.append("outAmount is not positive")
        return p

    @property
    def error(self) -> str:
        return f"{self.raw.get('router', '?')} errorCode={self.raw.get('errorCode')} " \
               f"{self.raw.get('errorMessage') or self.raw.get('error') or 'no transaction returned'}"


class JupiterClient:
    """The optional x-api-key header is set on the ApiClient by the wiring code (keyless works at 0.5 RPS)."""

    def __init__(self, client: ApiClient):
        self.client = client

    def order(self, input_mint: str, output_mint: str, amount: int, taker: str, slippage_bps: int,
              priority_fee_lamports: int | None = None, max_cap: bool = False) -> JupiterOrder:
        """max_cap: priority_fee_lamports is a ceiling for Jupiter's own estimate (broadcastFeeType=maxCap)."""
        params: dict[str, Any] = {
            "inputMint": input_mint, "outputMint": output_mint, "amount": str(amount), "taker": taker,
            "slippageBps": slippage_bps,
            "excludeRouters": "jupiterz",  # RFQ fills need a market-maker signature in slot 0: not trackable
        }
        if priority_fee_lamports is not None:
            params["priorityFeeLamports"] = priority_fee_lamports
            params["broadcastFeeType"] = "maxCap" if max_cap else "exactFee"
        return JupiterOrder(self.client.get_json("/order", params=params, use_cache=False))

    def execute(self, signed_tx_b64: str, request_id: str) -> dict[str, Any]:
        return self.client.post_json("/execute", {"signedTransaction": signed_tx_b64, "requestId": request_id})


def sign_transaction(tx_b64: str, keypair: Keypair) -> str:
    """Add our signature in our signer slot, keeping any other slots (JupiterZ RFQ needs a partial sign)."""
    tx = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
    msg = tx.message
    keys = list(msg.account_keys)
    me = keypair.pubkey()
    n_signers = msg.header.num_required_signatures
    if me not in keys[:n_signers]:
        raise ValueError("wallet is not a required signer of this transaction")
    idx = keys.index(me)
    sigs = list(tx.signatures)
    sigs[idx] = keypair.sign_message(to_bytes_versioned(msg))
    return base64.b64encode(bytes(VersionedTransaction.populate(msg, sigs))).decode()


def transaction_signature(signed_tx_b64: str) -> str:
    """The transaction id (first signature) of a signed transaction, known before it is sent."""
    return str(VersionedTransaction.from_bytes(base64.b64decode(signed_tx_b64)).signatures[0])


def load_keypair(secret: str) -> Keypair:
    """Accepts a base58 secret key (wallet export) or a JSON byte array (solana-keygen file contents)."""
    s = secret.strip()
    if s.startswith("["):
        import json

        return Keypair.from_bytes(bytes(json.loads(s)))
    return Keypair.from_base58_string(s)
