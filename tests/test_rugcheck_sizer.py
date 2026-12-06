import pytest

from conftest import clean_report, load_fixture, make_candidate, FakeRugClient
from meme_agents.agents.rugcheck import RugCheckAgent, evaluate_report
from meme_agents.agents.sizer import Sizer
from meme_agents.config import RugCheckConfig
from meme_agents.http import SourceError

CFG = RugCheckConfig()


def test_clean_report_passes():
    v = evaluate_report(clean_report(), CFG)
    assert v.passed, v.reasons


def test_real_report_fixture_is_evaluated():
    rep = load_fixture("rugcheck_report_bonk.json")
    assert evaluate_report(rep, RugCheckConfig(max_top10_holders_pct=60)).passed
    strict = evaluate_report(rep, RugCheckConfig(max_top10_holders_pct=30))
    assert not strict.passed and any("top-10" in r for r in strict.reasons)


@pytest.mark.parametrize("override, fragment", [
    ({"score_normalised": 80}, "risk score"),
    ({"score_normalised": None}, "no score"),
    ({"mintAuthority": "SomeAuth"}, "mint authority"),
    ({"freezeAuthority": "SomeAuth"}, "freeze authority"),
    ({"rugged": True}, "rugged"),
    ({"risks": [{"name": "Single holder ownership", "level": "danger"}]}, "danger"),
    ({"totalMarketLiquidity": 500}, "liquidity"),
    ({"topHolders": [{"address": "w", "owner": "w", "pct": 35.0}]}, "top holder"),
])
def test_risky_reports_are_rejected_with_reason(override, fragment):
    v = evaluate_report(clean_report(**override), CFG)
    assert not v.passed
    assert any(fragment in r for r in v.reasons), v.reasons


def test_amm_pool_holder_is_not_counted_as_a_whale():
    rep = clean_report(topHolders=[{"address": "pool", "owner": "ammowner", "pct": 60.0}],
                       knownAccounts={"ammowner": {"name": "Raydium", "type": "AMM"}})
    assert evaluate_report(rep, CFG).passed


def test_warn_level_risks_do_not_reject():
    assert evaluate_report(clean_report(risks=[{"name": "Mutable metadata", "level": "warn"}]), CFG).passed


def test_agent_propagates_outage_so_caller_cannot_trade_blind():
    agent = RugCheckAgent(FakeRugClient(down=True), CFG)
    with pytest.raises(SourceError):
        agent.check(make_candidate())


# ---- Sizer ---------------------------------------------------------------

def test_sizer_respects_pct_cap():
    d = Sizer(5, 3).size(equity=1000, cash=1000, open_positions=0)
    assert d.ok and d.size_quote == pytest.approx(50)


def test_sizer_respects_max_open_positions():
    d = Sizer(5, 3).size(equity=1000, cash=1000, open_positions=3)
    assert not d.ok and "open positions" in d.reason


def test_sizer_keeps_cash_buffer_and_reserve():
    d = Sizer(50, 3, cash_buffer_pct=10, reserve_quote=5).size(equity=100, cash=40, open_positions=0)
    # cap 50, available = 40 - 10 - 5 = 25
    assert d.ok and d.size_quote == pytest.approx(25)


def test_sizer_refuses_below_minimum_and_on_kill_switch_and_missing_config():
    assert not Sizer(5, 3, min_position_quote=100).size(1000, 1000, 0).ok
    assert not Sizer(5, 3).size(1000, 1000, 0, kill_switch=True).ok
    assert not Sizer(None, 3).size(1000, 1000, 0).ok
    assert not Sizer(5, None).size(1000, 1000, 0).ok
