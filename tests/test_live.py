import base64

import httpx
import pytest
from pydantic import SecretStr
from solders.keypair import Keypair
from solders.message import to_bytes_versioned
from solders.transaction import VersionedTransaction

from conftest import make_candidate
from live_mocks import ATA_RENT, FEES, Chain, Clock, MockJupiter, MockRpc, unsigned_tx_b64
from meme_agents.__main__ import main
from meme_agents.config import RiskConfig, Settings, load_risk_config
from meme_agents.db import Database
from meme_agents.executors.jupiter import JupiterClient, load_keypair, sign_transaction
from meme_agents.executors.live import LiveExecutor
from meme_agents.executors.solana_rpc import SolanaRpc
from meme_agents.http import ApiClient
from meme_agents.models import TradeIntent
from meme_agents.runtime import build_runtime
from meme_agents.safety import (HARD_MAX_WALLET_SOL, HARD_MAX_WALLET_THB, LiveStartRefused, check_live_startup,
                                wallet_cap_sol)

KP = Keypair()


def live_cfg(**over) -> RiskConfig:
    c = RiskConfig(mode="live", max_open_positions=2, daily_loss_kill_switch_pct=20)
    c.live.max_wallet_thb = 1000
    c.live.thb_per_usd = 35
    c.live.max_position_pct = 15
    for k, v in over.items():
        obj, attr = (c.live, k[5:]) if k.startswith("live_") else (c, k)
        setattr(obj, attr, v)
    return c


def live_settings(tmp_path, **env) -> Settings:
    base = {"LIVE_CONFIRM": "yes", "WALLET_PRIVATE_KEY": str(KP), "SOLANA_RPC_URL": "https://rpc.example",
            "DB_PATH": tmp_path / "l.db", "REPORTS_DIR": tmp_path / "r", "CONFIG_PATH": tmp_path / "none.yaml",
            "RUN_WORKER": False}
    base.update(env)
    return Settings(_env_file=None, **{k: v for k, v in base.items() if v is not None})


SOL_USD = 100.0  # cap = 1000 THB / (35 * 100) = 0.2857 SOL


def gate(settings, cfg, balance=0.2):
    return check_live_startup(settings, cfg, lambda: balance, lambda: SOL_USD)


# ---- start gate -------------------------------------------------------------

def test_default_mode_is_paper(tmp_path):
    assert RiskConfig().mode == "paper"
    s = Settings(_env_file=None)
    assert load_risk_config(tmp_path / "missing.yaml", s).mode == "paper"
    assert load_risk_config("config.yaml", s).mode == "paper"  # the committed config


def test_live_without_live_confirm_refuses(tmp_path):
    with pytest.raises(LiveStartRefused, match="LIVE_CONFIRM=yes"):
        gate(live_settings(tmp_path, LIVE_CONFIRM=None), live_cfg())
    with pytest.raises(LiveStartRefused, match="LIVE_CONFIRM=yes"):
        gate(live_settings(tmp_path, LIVE_CONFIRM="true"), live_cfg())


def test_live_without_live_confirm_process_does_not_start(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for k, v in {"MODE": "live", "DB_PATH": str(tmp_path / "x.db"), "CONFIG_PATH": str(tmp_path / "none.yaml")}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("LIVE_CONFIRM", raising=False)
    assert main(["serve"]) == 2
    assert "LIVE_CONFIRM=yes" in capsys.readouterr().err


@pytest.mark.parametrize("over, fragment", [
    ({"live_max_wallet_thb": None}, "wallet cap missing"),
    ({"live_max_wallet_thb": 5000}, "MAX_WALLET_THB"),
    ({"live_thb_per_usd": None}, "thb_per_usd"),
    ({"live_max_position_pct": None}, "per-trade cap"),
    ({"live_max_position_pct": 50}, "per-trade cap"),
    ({"max_open_positions": None}, "MAX_OPEN_POSITIONS"),
    ({"max_open_positions": 0}, "MAX_OPEN_POSITIONS"),
    ({"daily_loss_kill_switch_pct": None}, "daily_loss_kill_switch_pct"),
    ({"daily_loss_kill_switch_pct": 50}, "daily_loss_kill_switch_pct"),
    ({"live_auto_topup_enabled": True}, "auto_topup"),
    ({"live_thb_per_usd": 1}, "thb_per_usd"),
    ({"live_thb_per_usd": 100}, "thb_per_usd"),
    ({"max_slippage_pct": 6}, "max_slippage_pct"),
    ({"max_exit_slippage_pct": 30}, "max_exit_slippage_pct"),
    ({"max_open_positions": 4}, "MAX_OPEN_POSITIONS"),
    ({"live_min_lp_locked_pct": 0}, "min_lp_locked_pct"),
])
def test_live_missing_safety_criterion_refuses(tmp_path, over, fragment):
    with pytest.raises(LiveStartRefused) as e:
        gate(live_settings(tmp_path), live_cfg(**over))
    assert any(fragment in p for p in e.value.problems), e.value.problems


@pytest.mark.parametrize("env, fragment", [
    ({"WALLET_PRIVATE_KEY": None}, "WALLET_PRIVATE_KEY"),
    ({"SOLANA_RPC_URL": None}, "SOLANA_RPC_URL"),
])
def test_live_missing_secrets_refuses(tmp_path, env, fragment):
    with pytest.raises(LiveStartRefused, match=fragment):
        gate(live_settings(tmp_path, **env), live_cfg())


def test_live_refuses_when_wallet_balance_over_cap(tmp_path):
    cfg = live_cfg()
    cap = wallet_cap_sol(cfg, SOL_USD)
    assert cap == pytest.approx(1000 / 35 / 100)
    with pytest.raises(LiveStartRefused, match="exceeds cap"):
        gate(live_settings(tmp_path), cfg, balance=cap + 0.001)
    assert gate(live_settings(tmp_path), cfg, balance=cap - 0.001).cap_sol == pytest.approx(cap)


def test_max_wallet_sol_cannot_exceed_hard_thb_ceiling(tmp_path):
    cfg = live_cfg(live_max_wallet_thb=None, live_max_wallet_sol=1.0)
    assert wallet_cap_sol(cfg, SOL_USD) == pytest.approx(HARD_MAX_WALLET_THB / 35 / 100)
    with pytest.raises(LiveStartRefused, match="exceeds cap"):
        gate(live_settings(tmp_path), cfg, balance=0.5)


def test_max_wallet_sol_hard_ceiling(tmp_path):
    with pytest.raises(LiveStartRefused, match="MAX_WALLET_SOL"):
        gate(live_settings(tmp_path), live_cfg(live_max_wallet_sol=100))


def test_hard_sol_cap_holds_even_if_sol_price_is_wrong():
    # a broken feed saying SOL = $0.01 would make 1000 THB look like ~2,857 SOL
    assert wallet_cap_sol(live_cfg(), 0.01) == HARD_MAX_WALLET_SOL


def test_live_refuses_when_sol_price_unavailable(tmp_path):
    def boom():
        raise RuntimeError("down")
    with pytest.raises(LiveStartRefused, match="SOL/USD"):
        check_live_startup(live_settings(tmp_path), live_cfg(), lambda: 0.1, boom)


def test_build_runtime_runs_gate_before_creating_executor(tmp_path):
    with pytest.raises(LiveStartRefused):
        build_runtime(live_settings(tmp_path, LIVE_CONFIRM="no"), live_cfg())


def test_no_auto_topup_code_exists():
    import pathlib
    src = pathlib.Path(__file__).parents[1] / "src"
    text = "\n".join(p.read_text(encoding="utf-8") for p in src.rglob("*.py"))
    # the only mention of top-ups is the guard that forbids them
    assert "def topup" not in text.lower() and "def top_up" not in text.lower() and "def deposit" not in text.lower()


# ---- LiveExecutor ---------------------------------------------------------------

CAP = 1000 / 35 / SOL_USD  # 0.2857 SOL


def make_live(tmp_path, cfg=None, sol=200_000_000, cap_sol=CAP):
    clock = Clock()
    chain = Chain(clock, sol_lamports=sol)
    jup, rpc = MockJupiter(KP, chain), MockRpc(chain)
    cfg = cfg or live_cfg()
    db = Database(tmp_path / "live.db")
    jc = JupiterClient(ApiClient("https://api.jup.ag/swap/v2", per_second=1000, max_retries=0,
                                 transport=httpx.MockTransport(jup.handler), sleep=clock.sleep))
    r = SolanaRpc("https://rpc.example/?api-key=XYZ", transport=httpx.MockTransport(rpc.handler), sleep=clock.sleep)
    ex = LiveExecutor(db, cfg, KP, r, jc, sol_usd=lambda: SOL_USD, cap_sol=cap_sol, sleep=clock.sleep, clock=clock)
    return ex, db, jup, rpc, chain, clock


def buy_intent(size_sol=0.03):
    c = make_candidate(mint="TOKEN", price=0.0003)  # USD -> 0.000003 SOL
    return TradeIntent(candidate=c, size_quote=size_sol, ref_price=c.price_usd / SOL_USD, trade_id=1)


def test_live_open_signs_simulates_executes_confirms_and_records(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    f = ex.open(buy_intent())
    assert f.ok, f.error
    o = jup.orders[0]
    assert o["inputMint"].startswith("So111") and o["outputMint"] == "TOKEN"
    assert o["inAmount"] == str(30_000_000) and o["taker"] == str(KP.pubkey())
    assert o["slippageBps"] == 200  # pinned to the 2% entry cap
    tx = VersionedTransaction.from_bytes(base64.b64decode(jup.executes[0]["signedTransaction"]))
    assert tx.signatures[0].verify(KP.pubkey(), to_bytes_versioned(tx.message))
    assert f.signature == str(tx.signatures[0])
    assert rpc.calls.index("simulateTransaction") < rpc.calls.index("getSignatureStatuses")
    assert f.qty == pytest.approx(1000.0)  # 1e9 raw / 10^6, from the real wallet token delta
    assert f.fee == pytest.approx(FEES / 1e9)  # all-in cost from SOL balance delta minus route input
    assert len(ex.get_positions()) == 1


# B1 ---------------------------------------------------------------------------------

def test_execute_timeout_but_first_signature_landed_means_no_second_order(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    jup.execute_results = [{"raise": True, "landed": True}]
    f = ex.open(buy_intent())
    assert f.ok, f.error
    assert len(jup.orders) == 1 and len(jup.executes) == 1
    assert f.signature in chain.landed


def test_failed_to_land_code_but_signature_landed_means_no_second_order(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    jup.execute_results = [{"status": "Failed", "code": -1000, "landed": True}]
    f = ex.open(buy_intent())
    assert f.ok and len(jup.orders) == 1 and len(jup.executes) == 1


def test_requote_only_after_blockhash_provably_expired(tmp_path):
    ex, db, jup, rpc, chain, clock = make_live(tmp_path)
    jup.execute_results = [{"status": "Failed", "code": -1005, "landed": False}]
    f = ex.open(buy_intent())
    assert f.ok and len(jup.orders) == 2
    lvbh = int(jup.orders[0]["lastValidBlockHeight"])
    assert chain.height > lvbh  # we waited for expiry before the second order


def test_requote_without_lvbh_waits_expiry_window(tmp_path):
    ex, db, jup, rpc, chain, clock = make_live(tmp_path)
    jup.with_lvbh = False
    jup.execute_results = [{"raise": True, "landed": False}]
    f = ex.open(buy_intent())
    assert f.ok and len(jup.orders) == 2
    assert clock.t >= ex.cfg.live.blockhash_expiry_s


def test_gives_up_after_max_attempts_of_expired_signatures(tmp_path):
    cfg = live_cfg(); cfg.live.max_attempts = 3
    ex, db, jup, rpc, chain, _ = make_live(tmp_path, cfg)
    jup.execute_results = [{"status": "Failed", "code": -1000, "landed": False}] * 5
    f = ex.open(buy_intent())
    assert not f.ok and len(jup.executes) == 3 and ex.get_positions() == [] and ex.pending_positions() == []


def test_non_retryable_failure_stops_without_requote(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    jup.execute_results = [{"status": "Failed", "code": -2, "error": "invalid signed transaction", "landed": False}]
    f = ex.open(buy_intent())
    assert not f.ok and len(jup.orders) == 1


def test_onchain_revert_is_failure_not_retry(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    jup.execute_results = [{"status": "Success", "code": 0, "landed": False}]
    orig = jup.handler

    def handler(request):
        resp = orig(request)
        if request.url.path.endswith("/execute"):
            chain.reverted.add(resp.json()["signature"])
        return resp
    ex.jupiter.client._client._transport = httpx.MockTransport(handler)
    f = ex.open(buy_intent())
    assert not f.ok and "failed on-chain" in f.error and len(jup.orders) == 1


# B2 ---------------------------------------------------------------------------------

def test_no_buy_without_mint_decimals(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    rpc.balance_down = True
    f = ex.open(buy_intent())
    assert not f.ok and "not buying" in f.error and jup.orders == []


def test_unknown_outcome_becomes_pending_and_reconciles_to_open(tmp_path):
    ex, db, jup, rpc, chain, clock = make_live(tmp_path)
    jup.execute_results = [{"raise": True, "landed": True}]
    rpc.status_down = True  # cannot learn the outcome
    f = ex.open(buy_intent())
    assert not f.ok and f.extra["pending"] and f.signature
    assert len(jup.orders) == 1  # never re-sent
    assert [r["status"] for r in ex.pending_positions()] == ["pending_open"]
    assert ex.get_equity().positions_value == pytest.approx(0.03)  # counted at cost, not vanished
    rpc.status_down = False
    events = ex.reconcile()
    assert [e.kind for e in events] == ["reconciled_open"]
    assert ex.pending_positions() == [] and ex.get_positions()[0].qty == pytest.approx(1000)
    assert ex.reconcile() == []  # resolved once, not every tick


def test_pending_buy_that_never_landed_is_voided_once(tmp_path):
    from datetime import timedelta
    from meme_agents.models import utcnow
    ex, db, jup, rpc, chain, clock = make_live(tmp_path)
    jup.execute_results = [{"raise": True, "landed": False}]
    rpc.status_down = True
    ex.open(buy_intent())
    rpc.status_down = False
    assert ex.reconcile() == []  # still inside the grace window
    later = utcnow() + timedelta(seconds=ex.cfg.live.blockhash_expiry_s * 3)
    assert [e.kind for e in ex.reconcile(now=later)] == ["reconciled_void"]
    assert ex.reconcile(now=later) == []
    from meme_agents.reports import trade_stats
    assert trade_stats(db, "live")["trades"] == 0  # a void buy is not a trade


def test_pending_sell_resolves_to_closed_when_balance_zero(tmp_path):
    ex, db, jup, rpc, chain, clock = make_live(tmp_path)
    pid = ex.open(buy_intent()).position_id
    jup.out_amount = 40_000_000
    jup.execute_results = [{"raise": True, "landed": True}]
    rpc.status_down = True
    out = ex.close(pid, "sl")
    assert not out.ok and out.extra["pending"]
    assert ex.get_positions() == [] and ex.pending_positions()[0]["status"] == "pending_close"
    rpc.status_down = False
    events = ex.reconcile()
    assert [e.kind for e in events] == ["reconciled_close"]
    row = db.position_row(pid)
    assert row["status"] == "closed" and row["close_reason"] == "sl"
    assert ex.reconcile() == []


def test_zero_balance_position_closes_once_instead_of_looping(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    pid = ex.open(buy_intent()).position_id
    chain.token = 0  # sold elsewhere / late-landing sell
    f = ex.close(pid, "tp")
    assert f.ok and f.extra["balance_zero"]
    assert ex.get_positions() == []
    assert ex.close(pid, "tp").error.endswith("not open")


def test_reconcile_closes_open_position_whose_tokens_vanished(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    ex.open(buy_intent())
    chain.token = 0
    assert ex.reconcile() == []  # one empty read is not enough
    assert [e.kind for e in ex.reconcile()] == ["balance_zero"]
    assert ex.reconcile() == []


def test_single_empty_balance_read_does_not_drop_position(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    ex.open(buy_intent())
    held = chain.token
    chain.token = 0
    assert ex.reconcile() == []
    chain.token = held  # lagging node recovered
    assert ex.reconcile() == [] and ex.reconcile() == []
    assert len(ex.get_positions()) == 1


# B3 ---------------------------------------------------------------------------------

def test_exits_use_wider_exit_slippage_cap(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    pid = ex.open(buy_intent()).position_id
    jup.price_impact = -8.0  # > 2% entry cap, < 15% exit cap
    out = ex.close(pid, "sl")
    assert out.ok, out.error
    assert jup.orders[-1]["slippageBps"] == 1500


def test_exit_refused_above_exit_cap(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    pid = ex.open(buy_intent()).position_id
    jup.price_impact = -20.0
    out = ex.close(pid, "sl")
    assert not out.ok and out.extra["rejected"] and len(ex.get_positions()) == 1


# S3 ---------------------------------------------------------------------------------

def test_buy_refused_when_wallet_above_cap_plus_10pct(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path, sol=int(CAP * 1.11 * 1e9))
    f = ex.open(buy_intent())
    assert not f.ok and "no new buys" in f.error and jup.orders == []


def test_buy_refused_when_size_over_per_trade_cap(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    f = ex.open(buy_intent(size_sol=CAP * 0.16))  # live max_position_pct = 15
    assert not f.ok and "per-trade cap" in f.error and jup.orders == []


def test_buy_refused_without_cap_from_gate(tmp_path):
    ex, *_ = make_live(tmp_path, cap_sol=None)
    assert "no wallet cap" in ex.open(buy_intent()).error


# S5 ---------------------------------------------------------------------------------

@pytest.mark.parametrize("setup, fragment", [
    (lambda j, r: setattr(j, "in_amount_override", 1), "inAmount"),
    (lambda j, r: setattr(j, "out_amount", 0), "outAmount"),
    (lambda j, r: setattr(j, "request_id", ""), "requestId"),
    (lambda j, r: setattr(r, "simulate_err", {"InstructionError": [2, {"Custom": 6001}]}), "simulation failed"),
    (lambda j, r: setattr(j, "price_impact", -3.5), "price impact"),
])
def test_invalid_order_or_failed_simulation_is_never_sent(tmp_path, setup, fragment):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    setup(jup, rpc)
    f = ex.open(buy_intent())
    assert not f.ok and f.extra["rejected"] and fragment in f.error
    assert jup.executes == []


def test_live_close_sells_full_balance_and_books_real_proceeds(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    f = ex.open(buy_intent())
    jup.out_amount = 40_000_000  # 0.04 SOL back
    out = ex.close(f.position_id, "tp")
    assert out.ok
    assert jup.orders[-1]["inputMint"] == "TOKEN" and jup.orders[-1]["inAmount"] == str(1_000_000_000)
    assert out.extra["pnl"] == pytest.approx((0.04 - FEES / 1e9) - (0.03 + FEES / 1e9))
    assert ex.get_positions() == []


def test_live_equity_in_sol_from_rpc_balance(tmp_path):
    ex, *_ = make_live(tmp_path, sol=250_000_000)
    eq = ex.get_equity()
    assert eq.currency == "SOL" and eq.cash == pytest.approx(0.25)


def test_sign_transaction_keeps_other_signer_slots():
    tx_b64 = unsigned_tx_b64(KP)
    signed = VersionedTransaction.from_bytes(base64.b64decode(sign_transaction(tx_b64, KP)))
    assert signed.signatures[0].verify(KP.pubkey(), to_bytes_versioned(signed.message))
    with pytest.raises(ValueError):
        sign_transaction(tx_b64, Keypair())


def test_load_keypair_formats():
    assert load_keypair(str(KP)).pubkey() == KP.pubkey()
    assert load_keypair(str(list(bytes(KP)))).pubkey() == KP.pubkey()


def live_runtime(tmp_path, notifier, balance=0.2, cfg=None, db=None):
    from conftest import FakePriceFeed, FakeRugClient, FakeSource, clean_report
    from meme_agents.scanner.base import SourceRegistry

    cfg = cfg or live_cfg()
    cfg.scanner.min_age_minutes = 0
    cfg.scanner.sources = ["fake"]
    ex, db2, jup, rpc, chain, clock = make_live(tmp_path, cfg)
    reg = SourceRegistry()
    reg.register("fake", lambda **d: FakeSource([make_candidate(mint="TOKEN", price=0.0003)]))
    rt = build_runtime(live_settings(tmp_path), cfg, db=db2, registry=reg, executor=ex,
                       price_feed=FakePriceFeed({"TOKEN": 0.0003}),
                       rugcheck_client=FakeRugClient(default=clean_report(lpLockedPct=100)), notifier=notifier,
                       live_balance_sol=lambda: balance, live_sol_usd=lambda: SOL_USD)
    return rt, ex, jup, rpc, chain


def test_live_runtime_alerts_on_every_fill_and_exit(tmp_path, notifier, channel):
    rt, ex, *_ = live_runtime(tmp_path, notifier)
    rt.orchestrator.scan_once()
    assert [k for k, _ in channel.sent] == ["live_fill"]
    rt.orchestrator.close_position(ex.get_positions()[0].id, "manual")
    assert [k for k, _ in channel.sent] == ["live_fill", "live_exit"]


def test_live_rugcheck_rejects_unknown_lp_lock(tmp_path, notifier):
    from conftest import FakeRugClient, clean_report
    rt, ex, *_ = live_runtime(tmp_path, notifier)
    rt.orchestrator.rug.client = FakeRugClient(default=clean_report())  # no LP lock info
    rt.orchestrator.scan_once()
    assert ex.get_positions() == []
    assert "LP locked" in rt.db.recent_trades()[0]["reject_reason"]


def test_restart_with_wallet_over_cap_and_open_positions_is_exit_only(tmp_path, notifier, channel):
    from meme_agents.runtime import on_process_start
    rt, ex, *_ = live_runtime(tmp_path, notifier)
    rt.orchestrator.scan_once()
    assert len(ex.get_positions()) == 1
    # restart against the same DB file with the wallet now above its cap
    rt2, ex2, jup2, *_ = live_runtime(tmp_path, notifier, balance=1.0)
    assert rt2.orchestrator.exit_only and rt2.live_limits.exit_only
    on_process_start(rt2)
    assert "exit_only" in [k for k, _ in channel.sent]
    rt2.orchestrator.scan_once()
    assert jup2.orders == []  # no new buys
    rt2.orchestrator.close_position(ex2.get_positions()[0].id, "manual")  # exits still work
    assert ex2.get_positions() == []


def test_over_cap_without_open_positions_still_refuses(tmp_path):
    with pytest.raises(LiveStartRefused, match="exceeds cap"):
        check_live_startup(live_settings(tmp_path), live_cfg(), lambda: 1.0, lambda: SOL_USD)


# Review 2 / item 1: gasless / RFQ orders and blind re-quotes ------------------------------------------

def test_gasless_order_rejected_before_execute(tmp_path):
    """PoC: fee payer owns signature slot 0 -> our computed id was 1111..., never 'seen', re-quoted -> triple buy."""
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    jup.gasless_fee_payer = Keypair()
    f = ex.open(buy_intent())
    assert not f.ok and f.extra["rejected"]
    assert "fee payer" in f.error or "signatureFeePayer" in f.error
    assert jup.executes == [] and len(jup.orders) == 1
    assert chain.token == 0 and ex.get_positions() == [] and ex.pending_positions() == []


def test_signature_fee_payer_mismatch_rejected(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    jup.sig_fee_payer_override = str(Keypair().pubkey())  # tx still ours, but Jupiter says someone else pays
    f = ex.open(buy_intent())
    assert not f.ok and f.extra["rejected"] and "signatureFeePayer" in f.error
    assert jup.executes == []


def test_order_excludes_rfq_router(tmp_path):
    ex, db, jup, *_ = make_live(tmp_path)
    ex.open(buy_intent())
    assert jup.last_params["excludeRouters"] == "jupiterz"


def test_timeout_landed_but_rpc_never_shows_it_buys_exactly_once(tmp_path):
    """504 from /execute, the swap landed, our RPC never reports the signature: the token balance went up, so
    it must be treated as landed (pending -> reconcile), never re-quoted."""
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    jup.execute_results = [{"raise": True, "landed": True}]
    rpc.hide_landed = True
    f = ex.open(buy_intent())
    assert len(jup.orders) == 1 and len(jup.executes) == 1
    assert not f.ok and f.extra["pending"]
    assert [r["status"] for r in ex.pending_positions()] == ["pending_open"]
    from datetime import timedelta
    from meme_agents.models import utcnow
    later = utcnow() + timedelta(seconds=ex.cfg.live.blockhash_expiry_s * 3)
    assert [e.kind for e in ex.reconcile(now=later)] == ["reconciled_open"]
    assert ex.get_positions()[0].qty == pytest.approx(1000)


def test_sell_timeout_landed_but_unseen_is_not_resold(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    pid = ex.open(buy_intent()).position_id
    jup.execute_results = [{"raise": True, "landed": True}]
    rpc.hide_landed = True
    out = ex.close(pid, "sl")
    assert out.extra.get("pending") and len(jup.executes) == 2  # 1 buy + 1 sell, no second sell


def test_swap_time_budget_caps_blocking(tmp_path):
    cfg = live_cfg(); cfg.live.max_attempts = 10; cfg.live.max_swap_seconds = 200
    ex, db, jup, rpc, chain, clock = make_live(tmp_path, cfg)
    jup.execute_results = [{"status": "Failed", "code": -1000, "landed": False}] * 10
    f = ex.open(buy_intent())
    assert not f.ok and clock.t <= 200 + cfg.live.blockhash_expiry_s
    assert len(jup.executes) < 10


def test_balance_zero_close_is_critical_alert(tmp_path, notifier, channel):
    rt, ex, jup, rpc, chain = live_runtime(tmp_path, notifier)
    rt.orchestrator.scan_once()
    chain.token = 0
    rt.orchestrator.manage_once()  # first empty read: nothing yet
    rt.orchestrator.manage_once()  # second: closed
    assert "critical_balance_zero" in [k for k, _ in channel.sent]
    assert ex.get_positions() == []


# ---- per-trade costs: priority fee caps and token-account rent ----------------------

def test_priority_fee_is_capped_per_side(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    f = ex.open(buy_intent())
    assert f.ok
    assert jup.last_params["priorityFeeLamports"] == "100000" and jup.last_params["broadcastFeeType"] == "maxCap"
    assert ex.close(f.position_id, "sl").ok
    assert jup.last_params["priorityFeeLamports"] == "1000000"  # exits get more room


def test_order_quoting_priority_fee_above_cap_is_not_signed(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    jup.priority_fee = 150_000  # Jupiter ignored the cap
    f = ex.open(buy_intent())
    assert not f.ok and f.extra["rejected"] and "priority fee 150000" in f.error
    assert jup.executes == []


def test_exact_priority_fee_from_config_still_works(tmp_path):
    cfg = live_cfg()
    cfg.live.priority_fee_lamports = 20_000
    ex, db, jup, *_ = make_live(tmp_path, cfg=cfg)
    assert ex.open(buy_intent()).ok
    assert jup.last_params["priorityFeeLamports"] == "20000" and jup.last_params["broadcastFeeType"] == "exactFee"


def test_full_sell_then_rent_is_reclaimed_and_credited_to_the_trade(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    pid = ex.open(buy_intent()).position_id
    jup.out_amount = 40_000_000
    out = ex.close(pid, "tp")
    assert out.ok and chain.ata_open
    sol_before = chain.sol
    ex.reconcile()  # sends the close
    assert len(chain.closes) == 1 and not chain.ata_open
    assert chain.sol == sol_before + ATA_RENT - 5_000
    ex.reconcile()  # sees it confirmed and credits the trade
    refund = (ATA_RENT - 5_000) / 1e9
    assert db.position_row(pid)["pnl"] == pytest.approx(out.extra["pnl"] + refund)
    assert [e["kind"] for e in db.recent_events(5)][0] == "rent_refund"
    ex.reconcile()
    assert len(chain.closes) == 1  # done: nothing re-sent


def test_rent_reclaim_skips_a_token_bought_again(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    pid = ex.open(buy_intent()).position_id
    jup.out_amount = 40_000_000
    assert ex.close(pid, "tp").ok
    jup.out_amount = 1_000_000_000
    assert ex.open(buy_intent()).ok  # same token held again before the sweep ran
    ex.reconcile()
    assert chain.closes == [] and chain.ata_open


def test_rent_reclaim_gives_up_after_failed_simulations(tmp_path):
    ex, db, jup, rpc, chain, _ = make_live(tmp_path)
    pid = ex.open(buy_intent()).position_id
    assert ex.close(pid, "tp").ok
    rpc.simulate_err = {"InstructionError": [0, {"Custom": 37}]}  # e.g. Token-2022 withheld fees
    for _ in range(4):
        ex.reconcile()
    assert chain.closes == []
    assert any(e["kind"] == "rent_refund_failed" for e in db.recent_events(10))
    assert not db.query("SELECT 1 FROM kv WHERE key LIKE 'ata_close:%'")


def test_rent_reclaim_can_be_disabled(tmp_path):
    cfg = live_cfg()
    cfg.live.close_token_accounts = False
    ex, db, jup, rpc, chain, _ = make_live(tmp_path, cfg=cfg)
    pid = ex.open(buy_intent()).position_id
    assert ex.close(pid, "tp").ok
    ex.reconcile()
    assert chain.closes == []


def test_close_account_transaction_shape():
    from solders.hash import Hash
    from meme_agents.executors.token_accounts import TOKEN_2022_PROGRAM, build_close_tx
    acc = str(Keypair().pubkey())
    tx = VersionedTransaction.from_bytes(base64.b64decode(build_close_tx(
        KP, [{"address": acc, "program": TOKEN_2022_PROGRAM}], str(Hash.new_unique()))))
    msg = tx.message
    keys = [str(k) for k in msg.account_keys]
    assert keys[0] == str(KP.pubkey())  # we pay and sign
    (ix,) = msg.instructions
    assert keys[ix.program_id_index] == TOKEN_2022_PROGRAM and bytes(ix.data) == bytes([9])
    assert [keys[i] for i in ix.accounts] == [acc, str(KP.pubkey()), str(KP.pubkey())]  # rent back to us
    assert tx.signatures[0].verify(KP.pubkey(), to_bytes_versioned(msg))
    with pytest.raises(ValueError, match="not a token program"):
        build_close_tx(KP, [{"address": acc, "program": str(Keypair().pubkey())}], str(Hash.new_unique()))
