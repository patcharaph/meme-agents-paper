import json

import pytest
from fastapi.testclient import TestClient

from conftest import make_candidate
from helpers import paper_runtime
from meme_agents.alerts import MultiNotifier, build_notifier
from meme_agents.app import create_app
from meme_agents.config import Settings
from meme_agents.reports import ALLOWED_KEYS, max_drawdown_pct, write_summary
from meme_agents.runtime import on_process_start, on_process_stop

REQUIRED = {"date", "timezone", "mode", "equity", "pnl_day", "pnl_total", "trades", "wins", "losses",
            "max_drawdown", "running_status", "last_error"}


def test_max_drawdown_formula():
    assert max_drawdown_pct([100, 120, 90, 130, 117]) == pytest.approx(25.0)  # 120 -> 90
    assert max_drawdown_pct([100, 110, 120]) == 0
    assert max_drawdown_pct([]) == 0


def test_daily_summary_schema_and_honest_counts(settings, cfg, db, notifier):
    rt, src, feed = paper_runtime(settings, cfg, db, notifier,
                                  [make_candidate(mint="W"), make_candidate(mint="L")], prices={"W": 1.0, "L": 1.0})
    rt.orchestrator.manage_once()
    rt.orchestrator.scan_once()
    feed.prices.update(L=0.5)  # SL loss first -> visible drawdown
    rt.orchestrator.manage_once()
    feed.prices.update(W=2.0)  # then a TP win
    rt.orchestrator.manage_once()
    rt.write_summary()
    data = json.loads((settings.reports_dir / "daily-summary.json").read_text(encoding="utf-8"))
    assert REQUIRED <= set(data) <= ALLOWED_KEYS
    assert data["timezone"] == "Asia/Bangkok" and data["mode"] == "paper"
    assert data["trades"] == 2 and data["wins"] == 1 and data["losses"] == 1 and data["win_rate"] == 50
    closed_pnl = sum(p["pnl"] for p in db.closed_positions("paper"))
    assert data["pnl_total"] == pytest.approx(closed_pnl, abs=1e-6)  # summary matches the trade log
    assert data["max_drawdown"] > 0
    assert (settings.reports_dir / "history" / f"{data['date']}.json").exists()


def test_summary_rejects_unexpected_keys(tmp_path):
    with pytest.raises(ValueError):
        write_summary({"date": "2026-12-06", "WALLET_PRIVATE_KEY": "x"}, tmp_path)


def test_summary_never_contains_env_secrets(tmp_path, cfg, db, notifier):
    secret = "SUPERSECRETVALUE123"
    s = Settings(_env_file=None, DB_PATH=tmp_path / "x.db", REPORTS_DIR=tmp_path / "r", RUN_WORKER=False,
                 OPENROUTER_API_KEY=secret, ALERT_WEBHOOK_URL=f"https://hooks/{secret}", WALLET_PRIVATE_KEY=secret)
    rt, *_ = paper_runtime(s, cfg, db, notifier)
    rt.write_summary()
    assert secret not in (tmp_path / "r" / "daily-summary.json").read_text(encoding="utf-8")


def test_no_alert_channel_configured_app_keeps_running(caplog, tmp_path):
    n = build_notifier(Settings(_env_file=None), ["log", "webhook", "line", "email"], "paper")
    assert n.channels == []
    assert n.send("stopped", "x") is False
    assert "no alert channel configured" in caplog.text


def test_broken_channel_does_not_raise(channel):
    class Broken:
        name = "broken"
        def deliver(self, kind, text):
            raise RuntimeError("boom")
    n = MultiNotifier([Broken(), channel])
    assert n.send("kill_switch", "x") is True and channel.sent


def test_crash_loop_alert_and_stop_alert(settings, cfg, db, notifier, channel):
    rt, *_ = paper_runtime(settings, cfg, db, notifier)
    for _ in range(cfg.alerts.crash_loop_starts):
        on_process_start(rt)
    assert [k for k, _ in channel.sent] == ["crash_loop"]
    on_process_stop(rt)
    assert channel.sent[-1][0] == "stopped"
    assert db.get("running_status") == "stopped"


def test_app_health_state_and_dashboard(settings, cfg, db, notifier):
    rt, *_ = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A", symbol="<script>x</script>")],
                           prices={"A": 1.0})
    rt.orchestrator.scan_once()
    with TestClient(create_app(rt, run_worker=False)) as client:
        h = client.get("/health")
        assert h.status_code == 200 and h.json()["mode"] == "paper"
        st = client.get("/api/state").json()
        assert st["summary"]["mode"] == "paper"
        assert len(st["positions"]) == 1 and st["events"] and st["orders"]
        page = client.get("/")
        assert page.status_code == 200 and "esc(" in page.text  # untrusted token names are escaped client-side
