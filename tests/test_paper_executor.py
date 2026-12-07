from datetime import timedelta

import pytest

from conftest import make_candidate
from meme_agents.executors.base import slippage_estimate_pct
from meme_agents.executors.paper import PaperExecutor
from meme_agents.models import CloseReason, Position, Quote, TradeIntent, utcnow
from meme_agents.risk import evaluate_exit


def intent(c, size):
    return TradeIntent(candidate=c, size_quote=size, ref_price=c.price_usd, trade_id=1)


def test_open_applies_fee_and_slippage(db, cfg):
    ex = PaperExecutor(db, cfg)
    c = make_candidate(price=2.0, liquidity=100_000)
    f = ex.open(intent(c, 50))
    assert f.ok
    exp_slip = cfg.paper.base_slippage_pct + cfg.paper.impact_multiplier * 50 / 50_000 * 100
    assert f.slippage_pct == pytest.approx(exp_slip)
    assert f.fill_price == pytest.approx(2.0 * (1 + exp_slip / 100))
    exp_fee = 50 * cfg.paper.fee_pct / 100 + cfg.paper.network_fee_quote
    assert f.fee == pytest.approx(exp_fee)
    assert f.qty == pytest.approx((50 - exp_fee) / f.fill_price)
    assert ex.cash == pytest.approx(cfg.starting_equity - 50)
    assert len(ex.get_positions()) == 1


def test_open_rejected_when_slippage_over_default_2pct_cap(db, cfg):
    assert cfg.max_slippage_pct == 2
    ex = PaperExecutor(db, cfg)
    c = make_candidate(liquidity=4_000)  # 50 / 2000 = 2.5% impact + base
    f = ex.open(intent(c, 50))
    assert not f.ok and f.extra.get("rejected") and "slippage" in f.error
    assert ex.cash == cfg.starting_equity and ex.get_positions() == []


def test_slippage_cap_is_configurable(db, cfg):
    cfg.max_slippage_pct = 10
    f = PaperExecutor(db, cfg).open(intent(make_candidate(liquidity=4_000), 50))
    assert f.ok


def test_unknown_liquidity_means_infinite_slippage():
    assert slippage_estimate_pct(10, 0, 0.3, 1) == float("inf")


def test_close_round_trip_pnl_includes_costs(db, cfg):
    ex = PaperExecutor(db, cfg)
    f = ex.open(intent(make_candidate(price=1.0), 50))
    # flat price: round trip must lose money to fees and slippage
    out = ex.close(f.position_id, "manual")
    assert out.ok and out.extra["pnl"] < 0
    assert ex.get_positions() == []
    assert ex.cash == pytest.approx(cfg.starting_equity + out.extra["pnl"])


def test_exit_uses_wider_exit_cap_but_is_still_bounded(db, cfg):
    assert cfg.max_slippage_pct == 2 and cfg.max_exit_slippage_pct == 15
    ex = PaperExecutor(db, cfg)
    f = ex.open(intent(make_candidate(price=1.0), 50))
    # ~10% exit slippage: an entry would be refused, a stop-loss exit must still go through
    ex.mark_to_market({"MintAAA": Quote(mint="MintAAA", price_usd=1.0, liquidity_usd=1_000)})
    out = ex.close(f.position_id, "sl")
    assert out.ok and 2 < out.slippage_pct < 15


def test_close_refused_when_exit_slippage_over_exit_cap(db, cfg):
    ex = PaperExecutor(db, cfg)
    f = ex.open(intent(make_candidate(price=1.0), 50))
    ex.mark_to_market({"MintAAA": Quote(mint="MintAAA", price_usd=1.0, liquidity_usd=500)})  # pool drained
    out = ex.close(f.position_id, "sl")
    assert not out.ok and out.extra.get("rejected") and "exit cap" in out.error
    assert len(ex.get_positions()) == 1


def pos(entry=1.0, last=1.0, hw=None, age_min=1):
    return Position(id=1, trade_id=1, mint="m", symbol="M", pair="p", qty=10, entry_price=entry, cost=10,
                    opened_at=utcnow() - timedelta(minutes=age_min), high_water=hw or max(entry, last), last_price=last)


def test_exit_rules(cfg):
    cfg.stop_loss_pct, cfg.take_profit_pct, cfg.trailing_stop_pct, cfg.trailing_activate_pct = 15, 50, 12, 15
    cfg.max_hold_minutes = 240
    assert evaluate_exit(pos(last=0.84), cfg) == CloseReason.SL
    assert evaluate_exit(pos(last=1.5), cfg) == CloseReason.TP
    # ran to 1.40 (armed), fell 12%+ to 1.20 -> trailing
    assert evaluate_exit(pos(last=1.20, hw=1.40), cfg) == CloseReason.TRAILING_STOP
    # ran only to 1.10 (not armed), fell to 0.95 -> hold
    assert evaluate_exit(pos(last=0.95, hw=1.10), cfg) is None
    assert evaluate_exit(pos(last=1.0, age_min=300), cfg) == CloseReason.TIMEOUT
    assert evaluate_exit(pos(last=1.05), cfg) is None


def test_trailing_can_be_disabled(cfg):
    cfg.trailing_stop_pct = 0
    assert evaluate_exit(pos(last=1.20, hw=1.40), cfg) is None
    cfg.trailing_stop_pct = None
    assert evaluate_exit(pos(last=1.20, hw=1.40), cfg) is None



def test_trailing_floor_locks_a_small_profit_once_armed(cfg):
    from meme_agents.risk import trailing_stop_price
    cfg.trailing_stop_pct, cfg.trailing_activate_pct, cfg.trailing_floor_pct = 12, 15, 3
    # high +15.2%: plain trail would sit at 1.152*0.88 = 1.0138 (break-even after costs); floor lifts it to 1.03
    assert trailing_stop_price(1.0, 1.152, cfg) == pytest.approx(1.03)
    assert evaluate_exit(pos(last=1.025, hw=1.152), cfg) == CloseReason.TRAILING_STOP
    assert evaluate_exit(pos(last=1.035, hw=1.152), cfg) is None
    # bigger run: the trail is above the floor and wins
    assert trailing_stop_price(1.0, 1.40, cfg) == pytest.approx(1.232)
    # not armed yet: no trailing stop, floor does nothing
    assert trailing_stop_price(1.0, 1.10, cfg) is None
    assert evaluate_exit(pos(last=1.01, hw=1.10), cfg) is None
    cfg.trailing_floor_pct = 0  # off -> old behaviour
    assert trailing_stop_price(1.0, 1.152, cfg) == pytest.approx(1.01376)


def test_trailing_floor_must_sit_below_activation():
    from meme_agents.config import RiskConfig
    with pytest.raises(ValueError, match="trailing_floor_pct"):
        RiskConfig(trailing_activate_pct=15, trailing_floor_pct=15)
    assert RiskConfig(trailing_activate_pct=15, trailing_floor_pct=3).trailing_floor_pct == 3

def test_mark_to_market_tracks_high_water(db, cfg):
    ex = PaperExecutor(db, cfg)
    f = ex.open(intent(make_candidate(price=1.0), 50))
    ex.mark_to_market({"MintAAA": Quote(mint="MintAAA", price_usd=1.5, liquidity_usd=100_000)})
    ex.mark_to_market({"MintAAA": Quote(mint="MintAAA", price_usd=1.2, liquidity_usd=100_000)})
    p = ex.get_positions()[0]
    assert p.high_water == 1.5 and p.last_price == 1.2


def test_paper_fees_model_live_costs_by_token_age(db, cfg):
    cfg.paper.fee_pct, cfg.paper.network_fee_quote = 0.25, 0.0
    cfg.paper.platform_fee_pct, cfg.paper.platform_fee_pct_new_token, cfg.paper.network_fee_pct = 0.1, 0.5, 0.3
    ex = PaperExecutor(db, cfg)
    new = ex.open(intent(make_candidate(mint="N", price=1.0, age_min=60), 50))
    old = ex.open(intent(make_candidate(mint="O", price=1.0, age_min=60 * 24 * 10), 50))
    assert new.fee == pytest.approx(50 * (0.25 + 0.5 + 0.3) / 100)
    assert old.fee == pytest.approx(50 * (0.25 + 0.1 + 0.3) / 100)
