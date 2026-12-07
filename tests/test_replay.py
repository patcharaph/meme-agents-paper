"""Price ticks are recorded while open and after close; replay re-applies exit rules to them."""

from datetime import datetime, timedelta

import pytest

from conftest import make_candidate
from helpers import paper_runtime
from meme_agents.__main__ import main
from meme_agents.config import RiskConfig
from meme_agents.models import utcnow
from meme_agents.replay import format_table, parse_variant, run


def _path(db, pid, prices, start=None, step_s=10):
    start = start or utcnow()
    for i, p in enumerate(prices):
        db.execute("INSERT INTO price_ticks(position_id,ts,price,liquidity_usd) VALUES(?,?,?,?)",
                   (pid, (start + timedelta(seconds=step_s * (i + 1))).isoformat(), p, 100_000))


def test_ticks_recorded_while_open_and_after_close(settings, cfg, db, notifier):
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A", symbol="AAA")],
                                  prices={"A": 1.0})
    rt.orchestrator.scan_once()
    pid = rt.executor.get_positions()[0].id
    rt.orchestrator.manage_once()
    feed.prices["A"] = 2.0  # take profit
    rt.orchestrator.manage_once()
    assert not rt.executor.get_positions()
    feed.prices["A"] = 2.5  # closed, still watched
    rt.orchestrator.manage_once()
    assert [round(t["price"], 2) for t in db.ticks(pid)] == [1.0, 2.0, 2.5]
    cfg.watch_after_close_minutes = 0
    rt.orchestrator.manage_once()
    assert len(db.ticks(pid)) == 3


def _closed_position(rt, src, feed, mint, entry_then_exit=(1.0, 2.0)):
    feed.prices[mint] = entry_then_exit[0]
    src.items = [make_candidate(mint=mint, symbol=mint, age_min=60 * 24 * 10)]
    rt.orchestrator.scan_once()
    pid = next(p.id for p in rt.executor.get_positions() if p.mint == mint)
    feed.prices[mint] = entry_then_exit[1]
    rt.orchestrator.manage_once()
    return pid


def test_replay_baseline_matches_reality_and_variant_differs(settings, cfg, db, notifier):
    cfg.stop_loss_pct, cfg.take_profit_pct, cfg.trailing_stop_pct, cfg.trailing_activate_pct = 15, 50, 12, 15
    cfg.trailing_floor_pct, cfg.max_hold_minutes = 0, 240
    cfg.paper.base_slippage_pct = cfg.paper.impact_multiplier = 0.0
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [], prices={})
    pid = _closed_position(rt, src, feed, "A", (1.0, 0.8))  # real exit: stop loss
    row = db.position_row(pid)
    db.execute("DELETE FROM price_ticks WHERE position_id=?", (pid,))
    e = row["entry_price"]
    # recorded path: up 30% (trailing arms), back down to stop out at -20% from entry
    opened = datetime.fromisoformat(row["opened_at"])
    _path(db, pid, [e * 1.10, e * 1.30, e * 1.12, e * 0.80], start=opened)
    db.execute("UPDATE positions SET closed_at=? WHERE id=?", ((opened + timedelta(minutes=1)).isoformat(), pid))
    base = RiskConfig.model_validate(cfg.model_dump())
    name, wide = parse_variant("no_trail:trailing_stop_pct=off", base)
    results, skipped = run(db, "paper", {"current": base, name: wide})
    cur, nt = results
    assert skipped == 0
    assert cur.trades[0].reason == "trailing_stop" and cur.trades[0].exit_price == pytest.approx(e * 1.12)
    assert nt.trades[0].reason == "sl" and nt.trades[0].exit_price == pytest.approx(e * 0.80)
    assert cur.trades[0].ret_pct > 0 > nt.trades[0].ret_pct
    text = format_table(results, skipped)
    assert "current" in text and "no_trail" in text


def test_replay_marks_paths_that_end_before_an_exit_as_truncated(db, cfg):
    db.execute("INSERT INTO trades(id,mode,mint,state,created_at,updated_at) VALUES(1,'paper','X','CLOSED','t','t')")
    opened = utcnow() - timedelta(minutes=10)
    db.execute("INSERT INTO positions(id,trade_id,mode,mint,symbol,pair,qty,entry_price,cost,opened_at,high_water,"
               "last_price,status,closed_at,pnl) VALUES(1,1,'paper','X','X','p',10,1.0,10,?,1,1,'closed',?,0)",
               (opened.isoformat(), utcnow().isoformat()))
    _path(db, 1, [1.01, 1.02], start=opened)
    (vr,), _ = run(db, "paper", {"current": cfg})
    assert vr.truncated == 1


def test_parse_variant_only_accepts_exit_rules():
    base = RiskConfig()
    name, cfg = parse_variant("tight:stop_loss_pct=10,max_hold_minutes=none", base)
    assert name == "tight" and cfg.stop_loss_pct == 10 and cfg.max_hold_minutes is None
    with pytest.raises(ValueError, match="exit rules"):
        parse_variant("bad:max_position_pct=50", base)


def test_replay_cli_is_read_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DB_PATH", str(tmp_path / "r.db"))
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path / "none.yaml"))
    monkeypatch.setenv("MODE", "live")  # replay never runs the live gate or builds a wallet
    assert main(["replay", "-v", "wide:trailing_stop_pct=20"]) == 0
    out = capsys.readouterr().out
    assert "current" in out and "wide" in out
    assert main(["replay", "-v", "x:max_position_pct=50"]) == 2


def test_replay_skips_positions_closed_before_tick_recording(db, cfg):
    db.execute("INSERT INTO trades(id,mode,mint,state,created_at,updated_at) VALUES(1,'paper','X','CLOSED','t','t')")
    opened, closed = utcnow() - timedelta(minutes=30), utcnow() - timedelta(minutes=20)
    db.execute("INSERT INTO positions(id,trade_id,mode,mint,symbol,pair,qty,entry_price,cost,opened_at,high_water,"
               "last_price,status,closed_at,pnl) VALUES(1,1,'paper','X','X','p',10,1.0,10,?,1,1,'closed',?,0)",
               (opened.isoformat(), closed.isoformat()))
    _path(db, 1, [1.2, 1.3, 1.1], start=closed)  # only post-close prices (recorded after a deploy)
    (vr,), skipped = run(db, "paper", {"current": cfg})
    assert vr.n == 0 and skipped == 1
