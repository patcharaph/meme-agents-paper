"""Mock Jupiter + Solana RPC (no network in CI)."""

import base64
import json

import httpx
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.signature import Signature
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction


def unsigned_tx_b64(payer: Keypair) -> str:
    ix = transfer(TransferParams(from_pubkey=payer.pubkey(), to_pubkey=Keypair().pubkey(), lamports=1))
    msg = MessageV0.try_compile(payer.pubkey(), [ix], [], Hash.default())
    return base64.b64encode(bytes(VersionedTransaction.populate(msg, [Signature.default()]))).decode()


class MockJupiter:
    def __init__(self, keypair: Keypair):
        self.kp = keypair
        self.price_impact = -0.3
        self.out_amount = 1_000_000_000  # raw token units
        self.in_amount = None
        self.execute_results: list[dict] = []
        self.orders: list[dict] = []
        self.executes: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/order"):
            q = dict(request.url.params)
            self.orders.append(q)
            return httpx.Response(200, json={
                "transaction": unsigned_tx_b64(self.kp), "requestId": f"req{len(self.orders)}",
                "inAmount": q["amount"], "outAmount": str(self.out_amount), "priceImpact": self.price_impact,
                "slippageBps": int(q["slippageBps"]), "router": "metis", "prioritizationFeeLamports": 10_000,
                "signatureFeeLamports": 5_000,
            })
        if request.url.path.endswith("/execute"):
            body = json.loads(request.content)
            self.executes.append(body)
            res = self.execute_results.pop(0) if self.execute_results else {"status": "Success", "code": 0}
            res = {"signature": f"sig{len(self.executes)}", **res}
            if res["status"] == "Success":
                o = self.orders[-1]
                res.setdefault("totalInputAmount", o["amount"])
                res.setdefault("totalOutputAmount", str(self.out_amount))
            return httpx.Response(200, json=res)
        return httpx.Response(404)


class MockRpc:
    def __init__(self, balance_lamports=500_000_000, decimals=6, token_raw=1_000_000_000):
        self.balance = balance_lamports
        self.decimals = decimals
        self.token_raw = token_raw
        self.statuses: dict[str, dict | None] = {}
        self.default_status = {"confirmationStatus": "confirmed", "err": None}

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        m, p = body["method"], body["params"]
        if m == "getBalance":
            res = {"value": self.balance}
        elif m == "getTokenSupply":
            res = {"value": {"decimals": self.decimals}}
        elif m == "getTokenAccountsByOwner":
            res = {"value": [{"account": {"data": {"parsed": {"info": {"tokenAmount": {
                "amount": str(self.token_raw), "decimals": self.decimals}}}}}}]}
        elif m == "getSignatureStatuses":
            res = {"value": [self.statuses.get(p[0][0], self.default_status)]}
        else:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": {"message": "unknown"}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": res})
