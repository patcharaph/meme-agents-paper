"""Shadow portfolios: same candidates, own rules, own books; never touch the main bot's state."""

import pytest

from conftest import make_candidate
from helpers import paper_runtime
from meme_agents.app import create_app
from meme_agents.config import RiskConfig
from meme_agents.executors.paper import PaperExecutor
from meme_agents.shadow import build_shadows, shadow_config


def test_shadow_config_merges_and_refuses_plumbing():
    base = RiskConfig(shadows={"x": {}})
    cfg = shadow_config(base, "loose", {"stop_loss_pct": 10, "scanner": {"old_pool_min_spike_ratio": 2.0}})
    assert cfg.stop_loss_pct == 10 and cfg.scanner.old_pool_min_spike_ratio == 2.0
    assert cfg.scanner.min_liquidity_usd == base.scanner.min_liquidity_usd  # untouched keys kept
    assert cfg.mode == "paper" and cfg.shadows == {}
    for bad in ({"mode": "live"}, {"live": {}}, {"scanner": {"sources": []}}):
        with pytest.raises(ValueError, match="may not override"):
            shadow_config(base, "bad", bad)


def test_shadows_are_always_paper_books(db):
    (b,) = build_shadows(RiskConfig(mode="live", shadows={"a": {}}), db)
    assert isinstance(b.executor, PaperExecutor) and b.executor.mode == "shadow:a" and b.cfg.mode == "paper"


def test_shadow_takes_a_candidate_the_main_filters_reject_and_books_stay_separate(settings, cfg, db, notifier):
    cfg.scanner.max_age_minutes = 1440
    cfg.scanner.old_pool_min_spike_ratio = 3.0
    cfg.shadows = {"loose": {"scanner": {"old_pool_min_spike_ratio": 2.0}}}
    old_x24 = make_candidate(mint="OLD", symbol="OLD", age_min=60 * 24 * 30, vol_h1=12_000, vol_h6=30_000)  # x2.4
    new = make_candidate(mint="NEW", symbol="NEW", age_min=60)
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [old_x24, new], prices={"OLD": 1.0, "NEW": 1.0})
    (book,) = rt.orchestrator.shadows
    rt.orchestrator.scan_once()
    assert {p.mint for p in rt.executor.get_positions()} == {"NEW"}
    assert {p.mint for p in book.executor.get_positions()} == {"NEW", "OLD"}
    # separate books: main cash and stats unaffected by the shadow's extra trade
    assert db.get("shadow:loose:cash") < db.get("paper:cash")  # two shadow buys vs one main buy
    assert {t["mint"] for t in db.recent_trades(mode="paper")} == {"NEW"}
    assert {o["mode"] for o in db.recent_orders()} == {"paper"}  # shadows write no orders
    assert not any("OLD" in e["message"] for e in db.recent_events())  # nor events
    # exits use the shadow's own rules, on the same quotes
    feed.prices.update({"OLD": 2.0, "NEW": 2.0})
    rt.orchestrator.manage_once()
    assert book.summary()["trades"] == 2 and book.summary()["win_rate"] == 100.0
    assert len(rt.executor.get_positions()) == 0 and len(db.closed_positions("paper")) == 1


def test_main_cooldowns_ignore_shadow_trades(settings, cfg, db, notifier):
    cfg.shadows = {"s": {}}
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A")], prices={"A": 1.0})
    db.create_trade("shadow:s", "A", "A", "p", "fake", {})
    assert db.last_seen_mint("A") is None and db.last_seen_mint("A", "shadow:s") is not None


def test_shadows_keep_trading_when_main_kill_switch_is_tripped(settings, cfg, db, notifier):
    cfg.shadows = {"s": {}}
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A")], prices={"A": 1.0})
    db.set("kill_switch:paper", {"type": "daily", "drop_pct": 25})
    rt.orchestrator.scan_once()
    assert rt.executor.get_positions() == []
    assert len(rt.orchestrator.shadows[0].executor.get_positions()) == 1


def test_a_broken_shadow_never_breaks_the_main_bot(settings, cfg, db, notifier):
    cfg.shadows = {"s": {}}
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A")], prices={"A": 1.0})
    book = rt.orchestrator.shadows[0]
    book.enter = lambda c, v: (_ for _ in ()).throw(RuntimeError("boom"))
    book.manage = lambda q: (_ for _ in ()).throw(RuntimeError("boom"))
    rt.orchestrator.scan_once()
    rt.orchestrator.manage_once()
    assert len(rt.executor.get_positions()) == 1


def test_dashboard_shows_shadow_summaries(settings, cfg, db, notifier):
    from fastapi.testclient import TestClient
    cfg.shadows = {"s": {}}
    rt, *_ = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A")], prices={"A": 1.0})
    rt.orchestrator.scan_once()
    with TestClient(create_app(rt, run_worker=False)) as client:
        (sh,) = client.get("/api/state").json()["shadows"]
        assert sh["name"] == "s" and sh["open_positions"] == 1
        assert "Shadow portfolios" in client.get("/").text


def test_repo_config_new_only_shadow_skips_old_pool_spikes(settings, db, notifier):
    from pathlib import Path

    from meme_agents.config import load_risk_config

    cfg = load_risk_config(Path(__file__).resolve().parents[1] / "config.yaml", settings)
    cfg.mode = "paper"
    cfg.scanner.min_age_minutes = 0
    cfg.shadows = {"new_only": cfg.shadows["new_only"]}
    old_x5 = make_candidate(mint="OLD", symbol="OLD", age_min=60 * 24 * 30, vol_h1=25_000, vol_h6=30_000)  # x5
    new = make_candidate(mint="NEW", symbol="NEW", age_min=60)
    rt, src, feed = paper_runtime(settings, cfg, db, notifier, [old_x5, new], prices={"OLD": 1.0, "NEW": 1.0})
    (book,) = rt.orchestrator.shadows
    rt.orchestrator.scan_once()
    assert {p.mint for p in book.executor.get_positions()} == {"NEW"}
    assert "OLD" in {p.mint for p in rt.executor.get_positions()}  # the main bot still takes the spike
