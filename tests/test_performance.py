"""#25 part 2: performance report by group and portfolio, aggregates only."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from conftest import make_candidate
from helpers import paper_runtime
from meme_agents.__main__ import main
from meme_agents.db import Database
from meme_agents.performance import (build_performance, format_performance, hour_bucket, liquidity_bucket,
                                     pool_age_bucket, signal_kind, spike_bucket, stats)


def _row(pnl, pct, **kw):
    return {"pnl": pnl, "pnl_pct": pct, **kw}


def test_stats_expectancy_profit_factor_drawdown():
    rows = [_row(10, 20), _row(-5, -10), _row(-5, -10), _row(20, 40)]
    s = stats(rows)
    assert s["trades"] == 4 and s["wins"] == 2 and s["win_rate"] == 50
    assert s["expectancy_usd"] == 5 and s["expectancy_pct"] == 10
    assert s["avg_win_pct"] == 30 and s["avg_loss_pct"] == -10
    assert s["profit_factor"] == 3.0
    assert s["max_drawdown_usd"] == 10  # +10 -> 0
    assert s["small_sample"] is True
    assert stats([]) == {"trades": 0}
    assert stats([_row(1, 1)])["profit_factor"] is None  # no losses


def test_buckets():
    assert pool_age_bucket({"pool_age_minutes_at_entry": 30}) == "<1h"
    assert pool_age_bucket({"pool_age_minutes_at_entry": 60 * 24 * 30}) == ">7d"
    assert pool_age_bucket({}) == "unknown"
    assert liquidity_bucket({"liquidity_usd_at_entry": 46_000}) == "25-50k"
    assert spike_bucket({"signals": "new_pool|volume_spike x4.2"}) == "x3-5"
    assert spike_bucket({"signals": "new_pool"}) == "no spike"
    assert signal_kind({"signals": "volume_spike x4.2|new_pool"}) == "new_pool+volume_spike"
    assert hour_bucket({"opened_at": "2026-12-09T01:30:00+00:00"}) == "06-12h"  # 08:30 Bangkok


def test_report_portfolios_periods_and_no_mints(settings, cfg, db, notifier):
    cfg.shadows = {"tight": {"stop_loss_pct": 5}}
    rt, src, feed = paper_runtime(settings, cfg, db, notifier,
                                  [make_candidate(mint="MINTWIN"), make_candidate(mint="MINTLOSS")],
                                  prices={"MINTWIN": 1.0, "MINTLOSS": 1.0})
    rt.orchestrator.scan_once()
    feed.prices.update(MINTLOSS=0.7, MINTWIN=2.0)
    rt.orchestrator.manage_once()
    rep = build_performance(db, "paper", cfg.stop_loss_pct)
    allp = rep["periods"]["all_time"]
    assert allp["portfolios"]["paper"]["trades"] == 2 and "shadow:tight" in allp["portfolios"]
    assert set(allp["main_by"]) >= {"exit_reason", "signal", "pool_age", "liquidity_usd", "rug_score",
                                    "entry_hour_bkk", "config_version", "volume_spike"}
    assert sum(s["trades"] for s in allp["main_by"]["exit_reason"].values()) == 2
    # closed today -> not in "yesterday" nor in "last_7_days" (which ends yesterday)
    assert rep["periods"]["yesterday"]["portfolios"]["paper"] == {"trades": 0}
    tomorrow = datetime.now(timezone.utc) + timedelta(days=1)
    assert build_performance(db, "paper", 15, now=tomorrow)["periods"]["yesterday"]["portfolios"]["paper"][
        "trades"] == 2
    text = json.dumps(rep)
    assert "MINTWIN" not in text and "MINTLOSS" not in text
    assert "exit_reason" in format_performance(rep)


def test_runtime_writes_performance_with_summary(settings, cfg, db, notifier):
    rt, *_ = paper_runtime(settings, cfg, db, notifier)
    rt.write_summary()
    data = json.loads((settings.reports_dir / "performance.json").read_text(encoding="utf-8"))
    assert data["main_portfolio"] == "paper"


def test_broken_performance_never_breaks_summary(settings, cfg, db, notifier, monkeypatch):
    import meme_agents.performance as perf

    monkeypatch.setattr(perf, "build_performance", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    rt, *_ = paper_runtime(settings, cfg, db, notifier)
    rt.write_summary()
    assert (settings.reports_dir / "daily-summary.json").exists()


def test_performance_cli(settings, cfg, notifier, monkeypatch, tmp_path, capsys):
    path = tmp_path / "p.db"
    d = Database(path)
    rt, src, feed = paper_runtime(settings, cfg, d, notifier, [make_candidate(mint="A")], prices={"A": 1.0})
    rt.orchestrator.scan_once()
    feed.prices.update(A=0.5)
    rt.orchestrator.manage_once()
    d.close()
    monkeypatch.setenv("DB_PATH", str(path))
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.yaml"))
    assert main(["performance"]) == 0
    out = capsys.readouterr().out
    assert "portfolios:" in out and "paper by exit_reason:" in out


@pytest.mark.parametrize("period", ["yesterday", "last_7_days"])
def test_cli_periods(period, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "empty.db"))
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.yaml"))
    assert main(["performance", "--period", period]) == 0
    assert f"period: {period}" in capsys.readouterr().out


def test_excluded_trade_is_left_out_of_every_comparison(settings, cfg, db, notifier):
    from meme_agents.review import collect
    from meme_agents.shadow import summarize_book

    cfg.shadows = {"s": {}}
    rt, src, feed = paper_runtime(settings, cfg, db, notifier,
                                  [make_candidate(mint="FAKE"), make_candidate(mint="REAL")],
                                  prices={"FAKE": 1.0, "REAL": 1.0})
    rt.orchestrator.scan_once()
    feed.prices.update(FAKE=10.0, REAL=0.7)  # FAKE: a win at a fake price, REAL: a stop loss
    rt.orchestrator.manage_once()
    (fake,) = [p for p in db.closed_positions("shadow:s") if p["mint"] == "FAKE"]
    before = summarize_book("s", db, "shadow:s", rt.orchestrator.shadows[0].executor, rt.orchestrator.shadows[0].cfg)

    assert db.set_excluded(fake["trade_id"], "fake price") and not db.set_excluded(999999, "x")

    perf = build_performance(db, "paper", cfg.stop_loss_pct)
    assert perf["periods"]["all_time"]["portfolios"]["shadow:s"]["trades"] == 1
    assert perf["periods"]["all_time"]["portfolios"]["paper"]["trades"] == 2  # main trades are other rows
    assert perf["excluded_trades"] == {"shadow:s": 1}

    after = summarize_book("s", db, "shadow:s", rt.orchestrator.shadows[0].executor, rt.orchestrator.shadows[0].cfg)
    assert after["trades"] == before["trades"] - 1 == 1 and after["wins"] == 0 and after["excluded_trades"] == 1
    assert after["pnl_total"] == pytest.approx(before["pnl_total"] - fake["pnl"], abs=1e-3)

    day = datetime.fromisoformat(fake["closed_at"]).astimezone(timezone(timedelta(hours=7))).date()
    book = collect(db, cfg, day, "paper")["books"]["shadow:s"]
    assert book["excluded_trades"] == 1 and book["wins"] == 0
    assert [t["excluded_bad_data"] for t in book["trades"] if "excluded_bad_data" in t] == ["fake price"]

    db.set_excluded(fake["trade_id"], None)
    assert build_performance(db, "paper", cfg.stop_loss_pct)["excluded_trades"] == {}


def test_cli_exclude_trade(tmp_path, monkeypatch, capsys):
    path = tmp_path / "x.db"
    d = Database(path)
    d.execute("INSERT INTO trades(mode,mint,state,created_at,updated_at) VALUES('paper','M','CLOSED','t','t')")
    d.close()
    monkeypatch.setenv("DB_PATH", str(path))
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.yaml"))
    assert main(["exclude-trade", "1"]) == 2  # a reason is required
    assert main(["exclude-trade", "1", "--reason", "fake price"]) == 0
    assert main(["exclude-trade", "2", "--reason", "x"]) == 1
    assert Database(path).excluded_trades() == {1: "fake price"}
    assert main(["exclude-trade", "1", "--undo"]) == 0
    assert Database(path).excluded_trades() == {}
