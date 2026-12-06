import base64

import httpx
import pytest
from pydantic import SecretStr
from solders.keypair import Keypair
from solders.message import to_bytes_versioned
from solders.transaction import VersionedTransaction

from conftest import make_candidate
from live_mocks import MockJupiter, MockRpc, unsigned_tx_b64
from meme_agents.__main__ import main
from meme_agents.config import RiskConfig, Settings, load_risk_config
from meme_agents.db import Database
from meme_agents.executors.jupiter import JupiterClient, load_keypair, sign_transaction
from meme_agents.executors.live import LiveExecutor
from meme_agents.executors.solana_rpc import SolanaRpc
from meme_agents.http import ApiClient
from meme_agents.models import TradeIntent
from meme_agents.runtime import build_runtime
from meme_agents.safety import HARD_MAX_WALLET_THB, LiveStartRefused, check_live_startup, wallet_cap_sol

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
    cfg = live_cfg(live_max_wallet_thb=None, live_max_wallet_sol=100)
    assert wallet_cap_sol(cfg, SOL_USD) == pytest.approx(HARD_MAX_WALLET_THB / 35 / 100)
    with pytest.raises(LiveStartRefused, match="exceeds cap"):
        gate(live_settings(tmp_path), cfg, balance=1.0)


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


# ---- LiveExecutor -------------------------------------------------------------

def make_live(tmp_path, jup: MockJupiter, rpc: MockRpc, cfg=None):
    cfg = cfg or live_cfg()
    db = Database(tmp_path / "live.db")
    jc = JupiterClient(ApiClient("https://api.jup.ag/swap/v2", per_second=1000,
                                 transport=httpx.MockTransport(jup.handler), sleep=lambda s: None))
    r = SolanaRpc("https://rpc.example", transport=httpx.MockTransport(rpc.handler), sleep=lambda s: None)
    return LiveExecutor(db, cfg, KP, r, jc, sol_usd=lambda: SOL_USD, sleep=lambda s: None), db


def buy_intent(size_sol=0.03):
    c = make_candidate(mint="TOKEN", price=0.0003)  # USD -> 0.000003 SOL
    return TradeIntent(candidate=c, size_quote=size_sol, ref_price=c.price_usd / SOL_USD, trade_id=1)


def test_live_open_signs_executes_confirms_and_records(tmp_path):
    jup, rpc = MockJupiter(KP), MockRpc()
    ex, db = make_live(tmp_path, jup, rpc)
    f = ex.open(buy_intent())
    assert f.ok, f.error
    o = jup.orders[0]
    assert o["inputMint"].startswith("So111") and o["outputMint"] == "TOKEN"
    assert o["amount"] == str(30_000_000) and o["taker"] == str(KP.pubkey())
    assert o["slippageBps"] == "200"  # pinned to the 2% cap
    # the transaction sent to /execute carries a valid signature from our wallet
    tx = VersionedTransaction.from_bytes(base64.b64decode(jup.executes[0]["signedTransaction"]))
    assert tx.signatures[0].verify(KP.pubkey(), to_bytes_versioned(tx.message))
    assert jup.executes[0]["requestId"] == "req1"
    assert f.signature == "sig1"
    assert f.qty == pytest.approx(1000.0)  # 1e9 raw / 10^6
    assert f.fee == pytest.approx(15_000 / 1e9)
    assert len(ex.get_positions()) == 1


def test_live_open_not_sent_when_price_impact_over_cap(tmp_path):
    jup, rpc = MockJupiter(KP), MockRpc()
    jup.price_impact = -3.5
    ex, _ = make_live(tmp_path, jup, rpc)
    f = ex.open(buy_intent())
    assert not f.ok and f.extra["rejected"] and "price impact" in f.error
    assert jup.executes == []  # never signed or sent
    assert ex.get_positions() == []


def test_live_retries_with_fresh_order_when_tx_did_not_land(tmp_path):
    jup, rpc = MockJupiter(KP), MockRpc()
    jup.execute_results = [{"status": "Failed", "code": -1005, "error": "expired"}]
    ex, _ = make_live(tmp_path, jup, rpc)
    f = ex.open(buy_intent())
    assert f.ok and len(jup.orders) == 2 and len(jup.executes) == 2


def test_live_gives_up_after_max_attempts(tmp_path):
    jup, rpc = MockJupiter(KP), MockRpc()
    jup.execute_results = [{"status": "Failed", "code": -1000}] * 5
    cfg = live_cfg(); cfg.live.max_attempts = 3
    ex, _ = make_live(tmp_path, jup, rpc, cfg)
    f = ex.open(buy_intent())
    assert not f.ok and len(jup.executes) == 3 and ex.get_positions() == []


def test_live_non_retryable_failure_stops(tmp_path):
    jup, rpc = MockJupiter(KP), MockRpc()
    jup.execute_results = [{"status": "Failed", "code": -2, "error": "invalid signed transaction"}]
    ex, _ = make_live(tmp_path, jup, rpc)
    f = ex.open(buy_intent())
    assert not f.ok and len(jup.executes) == 1


def test_live_waits_for_own_rpc_confirmation(tmp_path):
    jup, rpc = MockJupiter(KP), MockRpc()
    rpc.statuses["sig1"] = {"confirmationStatus": "processed", "err": {"InstructionError": [0, "Custom"]}}
    ex, _ = make_live(tmp_path, jup, rpc)
    f = ex.open(buy_intent())
    assert not f.ok and "failed on-chain" in f.error and f.signature == "sig1"
    assert ex.get_positions() == []


def test_live_unconfirmed_is_not_recorded_or_resent(tmp_path):
    jup, rpc = MockJupiter(KP), MockRpc()
    rpc.statuses["sig1"] = None
    cfg = live_cfg(); cfg.live.confirm_timeout_s = 0
    ex, _ = make_live(tmp_path, jup, rpc, cfg)
    f = ex.open(buy_intent())
    assert not f.ok and "timeout" in f.error and len(jup.executes) == 1


def test_live_close_sells_full_balance(tmp_path):
    jup, rpc = MockJupiter(KP), MockRpc()
    ex, db = make_live(tmp_path, jup, rpc)
    f = ex.open(buy_intent())
    jup.out_amount = 40_000_000  # 0.04 SOL back
    out = ex.close(f.position_id, "tp")
    assert out.ok
    o = jup.orders[-1]
    assert o["inputMint"] == "TOKEN" and o["amount"] == str(rpc.token_raw)
    assert out.extra["pnl"] == pytest.approx(0.04 - 15_000 / 1e9 - (0.03 + 15_000 / 1e9))
    assert ex.get_positions() == []


def test_live_equity_in_sol_from_rpc_balance(tmp_path):
    ex, _ = make_live(tmp_path, MockJupiter(KP), MockRpc(balance_lamports=250_000_000))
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


def test_live_runtime_alerts_on_every_fill_and_exit(tmp_path, notifier, channel):
    from conftest import FakePriceFeed, FakeRugClient, FakeSource
    from meme_agents.scanner.base import SourceRegistry

    jup, rpc = MockJupiter(KP), MockRpc(balance_lamports=200_000_000)
    cfg = live_cfg()
    cfg.scanner.min_age_minutes = 0
    cfg.scanner.sources = ["fake"]
    ex, db = make_live(tmp_path, jup, rpc, cfg)
    reg = SourceRegistry()
    reg.register("fake", lambda **d: FakeSource([make_candidate(mint="TOKEN", price=0.0003)]))
    feed = FakePriceFeed({"TOKEN": 0.0003})
    rt = build_runtime(live_settings(tmp_path), cfg, db=db, registry=reg, executor=ex, price_feed=feed,
                       rugcheck_client=FakeRugClient(), notifier=notifier,
                       live_balance_sol=lambda: 0.2, live_sol_usd=lambda: SOL_USD)
    rt.orchestrator.scan_once()
    assert [k for k, _ in channel.sent] == ["live_fill"]
    rt.orchestrator.close_position(ex.get_positions()[0].id, "manual")
    assert [k for k, _ in channel.sent] == ["live_fill", "live_exit"]
