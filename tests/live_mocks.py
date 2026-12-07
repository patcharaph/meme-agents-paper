"""Mock Jupiter + Solana RPC sharing one simulated chain (no network in CI).

The chain tracks wallet SOL, token balance, which signatures landed, and block height driven by a fake clock,
so tests can express "execute timed out but the first signature actually landed".
"""

import base64
import json

import httpx
from solders.hash import Hash
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.signature import Signature
from solders.system_program import TransferParams, transfer
from solders.transaction import VersionedTransaction

from meme_agents.executors.jupiter import transaction_signature

SOL_MINT = "So11111111111111111111111111111111111111112"
FEES = 15_000  # priority + signature lamports per swap
ATA = "4Nd1mYFsBnnjqNhJkdBoKYLC8GAQ2e7aVLTgyVaJDWTq"  # the wallet's token account for the mock token
ATA_RENT = 2_039_280
TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"


def unsigned_tx_b64(payer: Keypair, fee_payer: Keypair | None = None) -> str:
    """Unsigned v0 tx where `payer` must sign. With fee_payer, someone else pays fees and owns signature slot 0
    (gasless / JupiterZ RFQ shape): our signature then is NOT the transaction id."""
    ix = transfer(TransferParams(from_pubkey=payer.pubkey(), to_pubkey=Keypair().pubkey(), lamports=1))
    fp = (fee_payer or payer).pubkey()
    msg = MessageV0.try_compile(fp, [ix], [], Hash.new_unique())  # unique -> unique signature
    n = msg.header.num_required_signatures
    return base64.b64encode(bytes(VersionedTransaction.populate(msg, [Signature.default()] * n))).decode()


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, dt: float) -> None:
        self.t += dt


class Chain:
    def __init__(self, clock: Clock, sol_lamports=200_000_000, token_raw=0, decimals=6):
        self.clock = clock
        self.sol = sol_lamports
        self.token = token_raw
        self.decimals = decimals
        self.landed: set[str] = set()
        self.reverted: set[str] = set()
        self.ata_open = token_raw > 0  # buys create the token account; selling everything leaves it empty
        self.closes: list[str] = []

    @property
    def height(self) -> int:
        return 1_000 + int(self.clock.t / 0.4)  # ~400 ms slots

    def apply(self, sig: str, order: dict) -> None:
        if order["inputMint"] == SOL_MINT:  # buy
            self.sol -= int(order["inAmount"]) + FEES
            self.token += int(order["outAmount"])
            self.ata_open = True
        else:  # sell
            self.token -= int(order["inAmount"])
            self.sol += int(order["outAmount"]) - FEES
        self.landed.add(sig)


class MockJupiter:
    def __init__(self, keypair: Keypair, chain: Chain):
        self.kp = keypair
        self.chain = chain
        self.price_impact = -0.3
        self.out_amount = 1_000_000_000
        self.in_amount_override = None
        self.request_id = None
        self.with_lvbh = True
        self.gasless_fee_payer: Keypair | None = None  # set -> RFQ/gasless-shaped order
        self.sig_fee_payer_override = None
        self.priority_fee = 10_000
        # each entry: {"status","code",...} plus optional "raise": True (HTTP failure) and "landed": bool
        self.execute_results: list[dict] = []
        self.orders: list[dict] = []
        self.executes: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/order"):
            q = dict(request.url.params)
            self.last_params = q
            fp = self.gasless_fee_payer
            o = {
                "transaction": unsigned_tx_b64(self.kp, fp),
                "requestId": self.request_id if self.request_id is not None else f"req{len(self.orders) + 1}",
                "inputMint": q["inputMint"], "outputMint": q["outputMint"],
                "inAmount": str(self.in_amount_override or q["amount"]), "outAmount": str(self.out_amount),
                "priceImpact": self.price_impact, "slippageBps": int(q["slippageBps"]), "router": "metis",
                "prioritizationFeeLamports": self.priority_fee, "signatureFeeLamports": 5_000, "taker": q["taker"],
                "signatureFeePayer": str(fp.pubkey()) if fp else q["taker"], "gasless": fp is not None,
            }
            if self.sig_fee_payer_override is not None:
                o["signatureFeePayer"] = self.sig_fee_payer_override
            if self.with_lvbh:
                o["lastValidBlockHeight"] = str(self.chain.height + 150)
            self.orders.append(o)
            return httpx.Response(200, json=o)
        if request.url.path.endswith("/execute"):
            body = json.loads(request.content)
            self.executes.append(body)
            sig = transaction_signature(body["signedTransaction"])
            if self.gasless_fee_payer is not None:  # Jupiter adds the payer's signature: real id differs from ours
                sig = f"payer-signed-{len(self.executes)}"
            spec = dict(self.execute_results.pop(0)) if self.execute_results else {"status": "Success", "code": 0}
            raise_http = spec.pop("raise", False)
            landed = spec.pop("landed", spec.get("status") == "Success")
            order = self.orders[-1]
            if landed:
                self.chain.apply(sig, order)
            if raise_http:
                return httpx.Response(504, json={"error": "gateway timeout"})
            res = {"signature": sig, **spec}
            if res.get("status") == "Success":
                res.setdefault("totalInputAmount", order["inAmount"])
                res.setdefault("totalOutputAmount", order["outAmount"])
            return httpx.Response(200, json=res)
        return httpx.Response(404)


class MockRpc:
    def __init__(self, chain: Chain):
        self.chain = chain
        self.status_down = False
        self.balance_down = False
        self.simulate_err = None
        self.send_lands = True
        self.status_override: dict[str, dict | None] = {}
        self.hide_landed = False  # RPC never reports any signature (e.g. lagging/broken index)
        self.calls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        m, p = body["method"], body["params"]
        self.calls.append(m)
        c = self.chain
        if m == "getSignatureStatuses":
            if self.status_down:
                return httpx.Response(503)
            sig = p[0][0]
            if self.hide_landed:
                st = None
            elif sig in self.status_override:
                st = self.status_override[sig]
            elif sig in c.reverted:
                st = {"confirmationStatus": "confirmed", "err": {"InstructionError": [0, "Custom"]}}
            elif sig in c.landed:
                st = {"confirmationStatus": "confirmed", "err": None}
            else:
                st = None
            res = {"value": [st]}
        elif self.balance_down and m in ("getBalance", "getTokenAccountsByOwner", "getTokenSupply"):
            return httpx.Response(503)
        elif m == "getBalance":
            res = {"value": c.sol}
        elif m == "getTokenSupply":
            res = {"value": {"decimals": c.decimals}}
        elif m == "getTokenAccountsByOwner":
            res = {"value": [{"pubkey": ATA, "account": {"owner": TOKEN_PROGRAM, "lamports": ATA_RENT, "data": {
                "parsed": {"info": {"tokenAmount": {"amount": str(c.token), "decimals": c.decimals}}}}}}]
                if (c.token or c.ata_open) else []}
        elif m == "getLatestBlockhash":
            res = {"value": {"blockhash": "11111111111111111111111111111111", "lastValidBlockHeight": c.height + 150}}
        elif m == "sendTransaction":
            tx = VersionedTransaction.from_bytes(base64.b64decode(p[0]))
            sig = str(tx.signatures[0])
            c.closes.append(sig)
            if self.send_lands:
                if c.token == 0 and c.ata_open:
                    c.ata_open = False
                    c.sol += ATA_RENT - 5_000
                    c.landed.add(sig)
                else:
                    c.reverted.add(sig)  # CloseAccount on a non-empty account fails on-chain
            res = sig
        elif m == "getBlockHeight":
            res = c.height
        elif m == "simulateTransaction":
            res = {"value": {"err": self.simulate_err}}
        else:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": {"message": "unknown"}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": res})
