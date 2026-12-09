"""#25 part 1: every trade carries the config version it ran under; the trade log joins all trade facts."""

import csv

import pytest

from conftest import make_candidate
from helpers import paper_runtime
from meme_agents.__main__ import main
from meme_agents.config import RiskConfig
from meme_agents.config_version import KV_KEY, config_version, register, rules_of, trading_rules
from meme_agents.db import Database
from meme_agents.trade_log import closed_trades, format_report, stop_loss_breakdown, write_csv


def test_version_changes_with_rules_not_with_plumbing():
    a = RiskConfig()
    assert config_version(a) == config_version(RiskConfig())
    assert config_version(a).startswith("c") and len(config_version(a)) == 9
    assert config_version(RiskConfig(stop_loss_pct=12)) != config_version(a)
    b = RiskConfig()
    b.scanner.min_liquidity_usd = a.scanner.min_liquidity_usd + 1
    assert config_version(b) != config_version(a)
    # plumbing and other portfolios do not change the main bot's version
    assert config_version(RiskConfig(scan_interval_s=a.scan_interval_s + 5)) == config_version(a)
    assert config_version(RiskConfig(shadows={"x": {"stop_loss_pct": 9}})) == config_version(a)
    assert "alerts" not in trading_rules(a) and "live" not in trading_rules(a)


def test_register_keeps_rules_for_lookup(db):
    cfg = RiskConfig(stop_loss_pct=11)
    v = register(db, cfg, "paper")
    register(db, cfg, "shadow:x")
    assert rules_of(db, v)["stop_loss_pct"] == 11
    assert db.get(KV_KEY)[v]["portfolios"] == ["paper", "shadow:x"]
    assert rules_of(db, "cnope") is None


def test_old_database_gets_the_column(tmp_path):
    path = tmp_path / "old.db"
    Database(path).close()
    # simulate a DB from before versioning: drop the column by rebuilding without it
    import sqlite3
    con = sqlite3.connect(path)
    cols = [r[1] for r in con.execute("PRAGMA table_info(trades)") if r[1] != "config_version"]
    con.executescript(f"CREATE TABLE t2 AS SELECT {','.join(cols)} FROM trades; DROP TABLE trades; "
                      "ALTER TABLE t2 RENAME TO trades;")
    con.close()
    d = Database(path)
    assert "config_version" in {r["name"] for r in d.query("PRAGMA table_info(trades)")}
    d.close()


def _sl_and_tp_run(settings, cfg, db, notifier):
    cfg.stop_loss_pct = 15
    cfg.take_profit_pct = 50
    cfg.shadows = {"tight": {"stop_loss_pct": 5}}
    rt, src, feed = paper_runtime(settings, cfg, db, notifier,
                                  [make_candidate(mint="W"), make_candidate(mint="L")], prices={"W": 1.0, "L": 1.0})
    rt.orchestrator.scan_once()
    feed.prices.update(L=0.70)  # gapped to -30% before the bot saw it: SL fills far below the -15% stop
    rt.orchestrator.manage_once()
    feed.prices.update(W=2.0)
    rt.orchestrator.manage_once()
    return rt


def test_trades_carry_their_portfolio_version(settings, cfg, db, notifier):
    rt = _sl_and_tp_run(settings, cfg, db, notifier)
    (book,) = rt.orchestrator.shadows
    main_v = {t["config_version"] for t in db.recent_trades(mode="paper")}
    shadow_v = {t["config_version"] for t in db.recent_trades(mode="shadow:tight")}
    assert main_v == {config_version(rt.cfg)} and shadow_v == {book.config_version}
    assert main_v != shadow_v
    assert rules_of(db, book.config_version)["stop_loss_pct"] == 5


def test_trade_log_rows_and_stop_loss_gap(settings, cfg, db, notifier, tmp_path):
    _sl_and_tp_run(settings, cfg, db, notifier)
    rows = {r["mint"]: r for r in closed_trades(db, "paper", stop_loss_pct=15)}
    loss, win = rows["L"], rows["W"]
    assert loss["close_reason"] == "sl" and win["close_reason"] == "tp"
    assert loss["stop_loss_pct"] == 15
    # exit ref is 30% below entry fill -> 15 points past the 15% stop (entry fill includes slippage)
    assert loss["exit_ref_vs_entry_pct"] < -29
    assert loss["gap_past_stop_pct"] == pytest.approx(loss["exit_ref_vs_entry_pct"] + 15, abs=1e-3)
    assert loss["gap_past_stop_pct"] < -14
    assert win["gap_past_stop_pct"] is None
    for r in (loss, win):
        assert r["config_version"] and r["entry_fee"] > 0 and r["exit_fee"] > 0 and r["hold_minutes"] is not None
        assert r["pnl"] == pytest.approx(r["size"] * r["pnl_pct"] / 100, rel=1e-3)
    # loss = price move - exit slippage - fees, roughly
    assert loss["pnl_pct"] < loss["exit_ref_vs_entry_pct"]
    b = stop_loss_breakdown(list(rows.values()))
    assert b["trades"] == 1 and b["avg_gap_past_stop_pct"] < -14
    out = tmp_path / "log.csv"
    write_csv(list(rows.values()), out)
    with out.open(encoding="utf-8") as f:
        assert len(list(csv.DictReader(f))) == 2
    assert "stop-loss breakdown" in format_report(list(rows.values()))


def test_trade_log_cli(settings, cfg, db, notifier, monkeypatch, tmp_path, capsys):
    path = tmp_path / "cli.db"
    file_db = Database(path)
    _sl_and_tp_run(settings, cfg, file_db, notifier)
    file_db.close()
    monkeypatch.setenv("DB_PATH", str(path))
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.yaml"))
    out = tmp_path / "rows.csv"
    assert main(["trade-log", "--mode", "paper", "--csv", str(out)]) == 0
    text = capsys.readouterr().out
    assert "closed trades: 2" in text and "avg_gap_past_stop_pct" in text and out.exists()
