"""Tests for the pre-live review (B3, S1, S6, S7, NICE items). Live-executor items are in test_live.py."""

import json
import time
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import clean_report, make_candidate
from helpers import paper_runtime
from meme_agents.agents.rugcheck import evaluate_report
from meme_agents.alerts import MultiNotifier
from meme_agents.app import create_app
from meme_agents.config import RugCheckConfig, Settings, load_risk_config
from meme_agents.executors.solana_rpc import SolanaRpc
from meme_agents.http import ApiClient, SourceError, redact
from meme_agents.models import Quote, utcnow
from meme_agents.risk import KillSwitch

ROOT = Path(__file__).parents[1]


# B3: exit failure alerts -------------------------------------------------------------

def opened_runtime(settings, cfg, db, notifier):
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A")], prices={"A": 1.0})
    rt.orchestrator.scan_once()
    pos = rt.executor.get_positions()[0]
    # drain the pool so every exit is refused (slippage far above the 15% exit cap)
    rt.executor.mark_to_market({"A": Quote(mint="A", price_usd=0.5, liquidity_usd=100)})
    return rt, pos


def test_stuck_exit_alerts_twice_then_one_summary_on_close(settings, cfg, db, notifier, channel):
    rt, pos = opened_runtime(settings, cfg, db, notifier)
    orch = rt.orchestrator
    kinds = lambda: [k for k, _ in channel.sent]  # noqa: E731
    assert orch.close_position(pos.id, "sl") is False  # 1st -> alert right away (rejected ones count too)
    assert kinds() == ["exit_failed"]
    for _ in range(3):
        orch.close_position(pos.id, "sl")
    assert kinds() == ["exit_failed"]
    orch.close_position(pos.id, "sl")  # 5th in a row -> one critical
    assert kinds() == ["exit_failed", "exit_failed_critical"]
    for _ in range(100):  # still stuck: quiet
        orch.close_position(pos.id, "sl")
    assert len(channel.sent) == 2 and db.get(f"exit_fail:{pos.id}")["count"] == 105
    rt.executor.mark_to_market({"A": Quote(mint="A", price_usd=0.5, liquidity_usd=1_000_000)})
    assert orch.close_position(pos.id, "sl") is True
    kind, text = channel.sent[-1]
    assert kind == "exit_recovered" and "105 refused/failed attempts" in text and "P/L" in text
    assert "exit cap" in text  # first error
    assert db.get(f"exit_fail:{pos.id}") is None


def test_exit_without_earlier_failures_sends_no_summary(settings, cfg, db, notifier, channel):
    rt, pos = opened_runtime(settings, cfg, db, notifier)
    rt.executor.mark_to_market({"A": Quote(mint="A", price_usd=0.5, liquidity_usd=1_000_000)})
    assert rt.orchestrator.close_position(pos.id, "sl") is True
    assert "exit_recovered" not in [k for k, _ in channel.sent]


# S1: no provider secrets anywhere ----------------------------------------------------------

def test_redact_helper():
    out = redact("Client error '403 Forbidden' for url 'https://mainnet.helius-rpc.com/?api-key=XYZ' "
                 "and https://x.quiknode.pro/SECRETPATH/ token=QQQ")
    assert "XYZ" not in out and "SECRETPATH" not in out and "QQQ" not in out
    assert "mainnet.helius-rpc.com" in out


def test_rpc_403_with_api_key_never_leaks(settings, cfg, db, notifier, channel):
    rpc = SolanaRpc("https://mainnet.helius-rpc.com/?api-key=XYZ",
                    transport=httpx.MockTransport(lambda r: httpx.Response(403, text="forbidden")),
                    sleep=lambda s: None)
    with pytest.raises(SourceError) as e:
        rpc.get_balance_lamports("owner")
    assert "XYZ" not in str(e.value)

    rt, *_ = paper_runtime(settings, cfg, db, notifier)
    raw = "rpc getBalance failed: Client error '403' for url 'https://mainnet.helius-rpc.com/?api-key=XYZ'"
    rt.logger.error("executor", raw)
    rt.notifier.send("live_order_failed", raw)
    rt.write_summary()
    summary = (settings.reports_dir / "daily-summary.json").read_text(encoding="utf-8")
    assert "XYZ" not in json.dumps(db.get("last_error"))
    assert "XYZ" not in summary and "XYZ" not in json.dumps(db.recent_events())
    assert all("XYZ" not in text for _, text in channel.sent)
    data = json.loads(summary)
    assert data["last_error"] == "executor:rpc_error"  # short category, not the raw message


def test_api_client_errors_are_redacted():
    c = ApiClient("https://api.example.com", per_second=1000, max_retries=0, sleep=lambda s: None,
                  transport=httpx.MockTransport(lambda r: httpx.Response(401, text="bad key apikey=XYZ")))
    with pytest.raises(SourceError) as e:
        c.get_json("/x", params={"api-key": "XYZ"})
    assert "XYZ" not in str(e.value)


def test_push_script_greps_provider_and_base58_patterns():
    text = (ROOT / "scripts" / "push_daily_summary.sh").read_text(encoding="utf-8")
    for frag in ("api-key", "apikey", "helius", "quicknode", "{64,}"):
        assert frag in text


# S6 ---------------------------------------------------------------------------------

def test_blank_env_example_loads_as_paper(tmp_path):
    env = tmp_path / ".env"
    env.write_text((ROOT / ".env.example").read_text(encoding="utf-8"), encoding="utf-8")
    s = Settings(_env_file=env)
    assert s.mode is None and s.smtp_port == 587 and s.reason_writer == "mock"
    assert load_risk_config(ROOT / "config.yaml", s).mode == "paper"


# S7 ---------------------------------------------------------------------------------

@pytest.mark.parametrize("report, fragment", [
    ([], "not a JSON object"),
    ("oops", "not a JSON object"),
    ({k: v for k, v in clean_report().items() if k != "topHolders"}, "topHolders"),
    (clean_report(topHolders=[]), "topHolders"),
    ({k: v for k, v in clean_report().items() if k != "mintAuthority"}, "mintAuthority"),
    ({k: v for k, v in clean_report().items() if k != "freezeAuthority"}, "freezeAuthority"),
])
def test_malformed_rug_reports_rejected(report, fragment):
    v = evaluate_report(report, RugCheckConfig())
    assert not v.passed and any(fragment in r for r in v.reasons)


def test_unknown_lp_lock_rejected_when_floor_set():
    v = evaluate_report(clean_report(), RugCheckConfig(min_lp_locked_pct=80))
    assert not v.passed and any("LP locked" in r for r in v.reasons)
    assert evaluate_report(clean_report(lpLockedPct=95), RugCheckConfig(min_lp_locked_pct=80)).passed


# NICE: cumulative loss stop, heartbeat -------------------------------------------------------

def test_total_loss_stop_across_days(db):
    from datetime import datetime, timezone
    ks = KillSwitch(db, "paper", pct=20, total_pct=50, starting_equity=lambda: 1000.0)
    days = [datetime(2026, 12, d, 5, tzinfo=timezone.utc) for d in range(1, 6)]
    equity = 1000.0
    for d in days[:3]:  # lose 15%/day: never trips the daily switch...
        assert not ks.update(equity, now=d)
        equity *= 0.85
        assert not ks.update(equity, now=d)
    equity = 490.0  # ...but the cumulative stop catches the slow bleed
    assert ks.update(equity, now=days[3])
    assert ks.state["type"] == "total"


def test_health_reports_stalled_worker(settings, cfg, db, notifier):
    rt, *_ = paper_runtime(settings, cfg, db, notifier)

    class Alive:
        def is_alive(self):
            return True

        def join(self, timeout=None):
            pass
    with TestClient(create_app(rt, run_worker=False)) as client:
        rt.thread = Alive()
        rt.heartbeat = time.monotonic()
        assert client.get("/health").status_code == 200
        rt.heartbeat = time.monotonic() - 10_000
        h = client.get("/health")
        assert h.status_code == 503 and h.json()["status"] == "worker_stalled"
        rt.thread = None


# S8: push script really works against a local bare remote ---------------------------------------

import shutil  # noqa: E402
import subprocess  # noqa: E402

BASH = shutil.which("bash")


def _git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout


@pytest.mark.skipif(BASH is None, reason="bash not available")
def test_push_script_publishes_to_reports_branch_from_separate_clone(tmp_path):
    remote = tmp_path / "remote.git"
    _git("init", "--bare", "-q", str(remote), cwd=tmp_path)
    work = tmp_path / "app"  # stands in for the docker checkout
    work.mkdir()
    _git("init", "-q", "-b", "main", cwd=work)
    _git("remote", "add", "origin", str(remote), cwd=work)
    (work / "reports" / "history").mkdir(parents=True)
    summary = {"date": "2026-12-06", "mode": "paper", "equity": 1000}
    (work / "reports" / "daily-summary.json").write_text(json.dumps(summary), encoding="utf-8")
    (work / "reports" / "history" / "2026-12-06.json").write_text(json.dumps(summary), encoding="utf-8")
    env = {**__import__("os").environ, "REPO_DIR": str(work), "REPORTS_CLONE": str(tmp_path / "clone"),
           "REPORT_REMOTE": str(remote), "SKIP_REFRESH": "1", "DEPLOY_KEY": str(tmp_path / "none")}
    script = ROOT / "scripts" / "push_daily_summary.sh"
    r = subprocess.run([BASH, str(script)], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr + r.stdout
    assert _git("ls-tree", "-r", "--name-only", "reports", cwd=remote).split() == [
        "reports/daily-summary.json", "reports/history/2026-12-06.json"]
    assert "main" not in _git("branch", cwd=remote)  # the app checkout was never pushed or pulled
    # second run with an update is a fast-forward commit on the same branch
    summary["equity"] = 990
    (work / "reports" / "daily-summary.json").write_text(json.dumps(summary), encoding="utf-8")
    assert subprocess.run([BASH, str(script)], env=env, capture_output=True, text=True).returncode == 0
    assert len(_git("log", "--oneline", "reports", cwd=remote).splitlines()) == 2

    # secret-shaped content blocks the push
    (work / "reports" / "daily-summary.json").write_text('{"x": "https://rpc.helius-rpc.com/?api-key=abc"}',
                                                          encoding="utf-8")
    r = subprocess.run([BASH, str(script)], env=env, capture_output=True, text=True)
    assert r.returncode == 1 and "refusing" in r.stderr
    assert len(_git("log", "--oneline", "reports", cwd=remote).splitlines()) == 2


def test_push_script_has_no_pull_or_autostash():
    text = (ROOT / "scripts" / "push_daily_summary.sh").read_text(encoding="utf-8")
    assert "--autostash" not in text and "git pull" not in text
    assert 'REPORT_BRANCH:-reports' in text


def test_misspelled_config_key_fails_loudly(tmp_path):
    import pydantic
    bad = tmp_path / "c.yaml"
    bad.write_text("max_exit_slipage_pct: 40\n", encoding="utf-8")
    with pytest.raises(pydantic.ValidationError):
        load_risk_config(bad)


def test_heartbeat_not_updated_when_round_throws(settings, cfg, db, notifier):
    import threading
    rt, *_ = paper_runtime(settings, cfg, db, notifier)

    def boom():
        raise RuntimeError("bad round")
    rt.orchestrator.manage_once = boom
    rt.heartbeat = None
    t = threading.Thread(target=rt._loop, daemon=True)
    t.start()
    time.sleep(1.5)
    rt.stop_event.set()
    t.join(5)
    assert rt.heartbeat is None
    assert "round failed" in db.get("last_error")["message"]
