from conftest import FakeRugClient, clean_report, make_candidate
from helpers import paper_runtime
from meme_agents.models import TradeState
from meme_agents.risk import KillSwitch


def states(db):
    return {t["mint"]: t for t in db.recent_trades()}


def test_full_paper_pipeline_open_then_take_profit(settings, cfg, db, notifier, channel):
    c = make_candidate(mint="GOOD", price=1.0)
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [c], prices={"GOOD": 1.0})
    rt.orchestrator.scan_once()
    t = states(db)["GOOD"]
    assert t["state"] == TradeState.OPEN
    assert len(rt.executor.get_positions()) == 1
    feed.prices["GOOD"] = 2.0  # +100% > take profit
    rt.orchestrator.manage_once()
    t = states(db)["GOOD"]
    assert t["state"] == TradeState.CLOSED and t["close_reason"] == "tp"
    orders = db.recent_orders()
    assert [o["side"] for o in reversed(orders)] == ["buy", "sell"]
    assert all(o["reason"] and o["fee"] is not None and o["equity_after"] for o in orders)
    kinds = [e["kind"] for e in db.recent_events()]
    for k in ("candidate", "rug_pass", "sized", "open", "close"):
        assert k in kinds
    assert channel.sent == []  # paper fills do not page anybody


def test_rug_rejection_is_logged_and_never_sized(settings, cfg, db, notifier):
    rug = FakeRugClient(reports={"BAD": clean_report(mintAuthority="x")})
    rt, *_ = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="BAD")], rug=rug)
    rt.orchestrator.scan_once()
    t = states(db)["BAD"]
    assert t["state"] == TradeState.REJECTED and "mint authority" in t["reject_reason"]
    assert not [e for e in db.recent_events() if e["agent"] == "sizer"]
    assert rt.executor.get_positions() == []


def test_rugcheck_outage_means_no_trade(settings, cfg, db, notifier):
    rt, *_ = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="X")], rug=FakeRugClient(down=True))
    rt.orchestrator.scan_once()
    assert states(db)["X"]["state"] == TradeState.FAILED
    assert rt.executor.get_positions() == []
    assert "RugCheck unavailable" in db.get("last_error")["message"]


def test_price_feed_outage_keeps_positions_and_logs(settings, cfg, db, notifier):
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A")], prices={"A": 1.0})
    rt.orchestrator.scan_once()
    feed.down = True
    rt.orchestrator.manage_once()
    assert len(rt.executor.get_positions()) == 1
    assert "price feed unavailable" in db.get("last_error")["message"]


def test_slippage_rejection_logged_as_rejected_order(settings, cfg, db, notifier):
    cfg.max_slippage_pct = 0.5  # 50 into a 25k pool: 0.3% base + 0.4% impact = 0.7% > 0.5%
    rt, *_ = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="THIN", liquidity=25_000)])
    rt.orchestrator.scan_once()
    assert states(db)["THIN"]["state"] == TradeState.REJECTED
    o = db.recent_orders()[0]
    assert o["status"] == "rejected" and "slippage" in o["error"]


def test_max_open_positions_enforced_through_pipeline(settings, cfg, db, notifier):
    cfg.max_open_positions = 2
    cands = [make_candidate(mint=f"M{i}") for i in range(4)]
    rt, *_ = paper_runtime(settings, cfg, db, notifier, cands, prices={f"M{i}": 1.0 for i in range(4)})
    rt.orchestrator.scan_once()
    assert len(rt.executor.get_positions()) == 2
    assert sum(1 for t in db.recent_trades() if t["state"] == TradeState.REJECTED) == 2


def test_kill_switch_stops_new_positions_and_survives_restart(settings, cfg, db, notifier, channel):
    cfg.max_position_pct = 50
    cfg.max_open_positions = 1
    cfg.kill_switch_close_positions = True
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A")], prices={"A": 1.0})
    rt.orchestrator.manage_once()  # records day-start equity 1000
    rt.orchestrator.scan_once()
    assert len(rt.executor.get_positions()) == 1
    feed.prices["A"] = 0.5  # 500 position halves -> equity ~ -25%; SL would also fire, kill switch wins
    rt.orchestrator.manage_once()
    assert rt.kill_switch.active
    assert any(k == "kill_switch" for k, _ in channel.sent)
    assert rt.executor.get_positions() == []
    assert states(db)["A"]["close_reason"] == "kill_switch"

    # new candidates are ignored while active
    src.items = [make_candidate(mint="B")]
    rt.orchestrator.scan_once()
    assert "B" not in states(db)

    # "restart": a fresh KillSwitch over the same DB is still active (auto-restart must not re-arm)
    assert KillSwitch(db, "paper", 20).active
    rt2, *_ = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="C")], prices={"C": 1.0})
    rt2.orchestrator.scan_once()
    assert "C" not in states(db)

    # owner reset re-arms and re-bases the day
    rt2.kill_switch.reset(rt2.executor.get_equity().equity)
    rt2.orchestrator.manage_once()
    assert not rt2.kill_switch.active
    rt2.orchestrator.scan_once()
    assert states(db)["C"]["state"] == TradeState.OPEN


def test_kill_switch_threshold(db):
    ks = KillSwitch(db, "paper", 20)
    assert not ks.update(1000)
    assert not ks.update(801)
    assert ks.update(800)
    assert ks.active and ks.state["drop_pct"] == 20
    assert not ks.update(700)  # only reports the trip once


def test_stop_loss_blocks_rebuy_of_that_token_end_to_end(settings, cfg, db, notifier):
    cfg.scanner.candidate_cooldown_minutes = 0  # only the stop-loss cooldown can block the re-buy
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A", symbol="AAA"),
                                                               make_candidate(mint="B", symbol="BBB")],
                                  prices={"A": 1.0, "B": 1.0})
    rt.orchestrator.scan_once()
    feed.prices["A"] = 0.5  # A stops out, B takes profit
    feed.prices["B"] = 2.0
    rt.orchestrator.manage_once()
    assert db.last_stop_loss("A", "paper") is not None and db.last_stop_loss("B", "paper") is None
    feed.prices.update({"A": 0.5, "B": 2.0})
    rt.orchestrator.scan_once()
    held = {p.mint for p in rt.executor.get_positions()}
    assert held == {"B"}  # B may be bought again; A may not
