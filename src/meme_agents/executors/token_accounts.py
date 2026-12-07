"""Closing emptied SPL token accounts to get their rent (~0.002 SOL each) back.

Buying a token creates an associated token account funded with rent. Selling the whole balance through
Jupiter /order leaves that account open and empty (Jupiter's docs do not say it is closed), so the rent stays
locked. Closing it is one CloseAccount instruction signed by the owner; the lamports return to the wallet.
Only accounts with a zero balance can be closed: the instruction fails on-chain otherwise.
"""

from __future__ import annotations

import base64

from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
TOKEN_PROGRAMS = frozenset({TOKEN_PROGRAM, TOKEN_2022_PROGRAM})
CLOSE_ACCOUNT = 9  # SPL Token and Token-2022 share this instruction index
SIGNATURE_FEE_LAMPORTS = 5_000


def close_account_ix(account: str, owner: Pubkey, program: str) -> Instruction:
    if program not in TOKEN_PROGRAMS:
        raise ValueError(f"not a token program: {program}")
    acc = Pubkey.from_string(account)
    return Instruction(Pubkey.from_string(program), bytes([CLOSE_ACCOUNT]), [
        AccountMeta(acc, is_signer=False, is_writable=True),
        AccountMeta(owner, is_signer=False, is_writable=True),  # rent goes back to the owner
        AccountMeta(owner, is_signer=True, is_writable=False),
    ])


def build_close_tx(keypair: Keypair, accounts: list[dict], blockhash: str) -> str:
    """Signed base64 v0 transaction closing every given {address, program} account; the owner pays."""
    owner = keypair.pubkey()
    ixs = [close_account_ix(a["address"], owner, a["program"]) for a in accounts]
    msg = MessageV0.try_compile(owner, ixs, [], Hash.from_string(blockhash))
    return base64.b64encode(bytes(VersionedTransaction(msg, [keypair]))).decode()
