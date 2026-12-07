"""Market books: BTC/ETH and gold/ETF as separate paper portfolios with a trend strategy."""

from datetime import timedelta

import httpx
import pytest

from helpers import paper_runtime
from meme_agents.books import BookSpec, MarketBook, build_books
from meme_agents.config import RiskConfig
from meme_agents.executors.paper import PaperExecutor
from meme_agents.http import ApiClient, SourceError
from meme_agents.markets.bars import Bar, BinanceBars, YahooBars
from meme_agents.models import Quote, utcnow
from meme_agents.strategies.trend import TrendConfig, entry_signal, trend_broken

ST = TrendConfig(interval="1h", fast_ema=3, slow_ema=6, breakout_bars=5)


def bars_from(closes):
    t0 = utcnow() - timedelta(hours=len(closes) + 1)
    return [Bar(t0 + timedelta(hours=i), c, c * 1.001, c * 0.999, c) for i, c in enumerate(closes)]


RISING = [100 + i for i in range(30)]
FALLING = [130 - i for i in range(30)]


class FakeBars:
    name, venue = "fake", "fakex"

    def __init__(self, series, prices, open_=True):
        self.series, self.prices, self.open_ = series, prices, open_
        self.fail = False

    def bars(self, symbol, interval, limit):
        if self.fail:
            raise SourceError("down")
        return bars_from(self.series[symbol])[-limit:]

    def quotes(self, symbols):
        return {s: Quote(mint=s, price_usd=self.prices[s], liquidity_usd=1e12) for s in symbols if s in self.prices}

    def is_open(self, now=None):
        return self.open_

    def display(self, s):
        return s.replace("USDT", "")

    def asset_class(self, s):
        return "gold" if s == "GLD" else "crypto_major"


def book(db, data, **rules):
    base = RiskConfig(books={})
    rules = {"max_position_pct": 30, "max_open_positions": 2, "stop_loss_pct": 4, "take_profit_pct": 0,
             "trailing_stop_pct": 5, "trailing_activate_pct": 4, "trailing_floor_pct": 1, **rules}
    from meme_agents.shadow import shadow_config

    spec = BookSpec(market="crypto_majors", symbols=list(data.series), strategy=ST, rules=rules)
    return MarketBook("t", spec, shadow_config(base, "t", rules), db, data, clock=lambda: 0.0)


def test_trend_signal():
    assert entry_signal(bars_from(RISING), ST)[0]
    assert not entry_signal(bars_from(FALLING), ST)[0]
    assert not entry_signal(bars_from(RISING[:5]), ST)[0]  # not enough history
    assert trend_broken(bars_from(FALLING), ST) and not trend_broken(bars_from(RISING), ST)
    with pytest.raises(ValueError):
        TrendConfig(fast_ema=50, slow_ema=20)


def test_book_enters_on_signal_in_its_own_paper_book(db):
    data = FakeBars({"BTCUSDT": RISING, "ETHUSDT": FALLING}, {"BTCUSDT": 130.0, "ETHUSDT": 101.0})
    b = book(db, data)
    b.scan()
    (pos,) = b.executor.get_positions()
    assert pos.mint == "BTCUSDT" and b.mode == "book:t"
    t = db.trade(pos.trade_id)
    assert t["asset_class"] == "crypto_major" and t["venue"] == "fakex" and "breakout" in t["reason_text"]
    assert pos.cost == pytest.approx(300, rel=0.01)  # 30% of 1000
    assert db.open_positions("paper") == [] and db.recent_trades(mode="paper") == []
    b.scan()  # already held: no second position
    assert len(b.executor.get_positions()) == 1


def test_book_exits_on_stop_loss_only_while_market_open(db):
    data = FakeBars({"GLD": RISING}, {"GLD": 130.0})
    b = book(db, data)
    b.scan()
    data.prices["GLD"] = 120.0  # -7.7% < -4% stop
    data.open_ = False
    b.manage()
    assert len(b.executor.get_positions()) == 1  # exchange closed: marked, not sold
    data.open_ = True
    b.manage()
    assert b.executor.get_positions() == []
    assert db.closed_positions("book:t")[0]["close_reason"] == "sl"


def test_book_closes_on_trend_break_and_cools_down(db):
    data = FakeBars({"BTCUSDT": RISING}, {"BTCUSDT": 130.0})
    b = book(db, data)
    b.scan()
    data.series["BTCUSDT"] = FALLING
    b.scan()
    assert db.closed_positions("book:t")[0]["close_reason"] == "scanner_invalidated"
    data.series["BTCUSDT"] = RISING
    b.scan()  # signal again, but inside the re-entry cooldown
    assert b.executor.get_positions() == []


def test_book_kill_switch_closes_and_blocks(db):
    data = FakeBars({"BTCUSDT": RISING}, {"BTCUSDT": 130.0})
    b = book(db, data, daily_loss_kill_switch_pct=5, stop_loss_pct=50)
    b.scan()
    b.manage()  # first snapshot of the day = the daily baseline
    data.prices["BTCUSDT"] = 70.0  # position -46% (inside the 50% stop) -> book equity about -14%
    b.manage()
    assert b.kill.active and b.executor.get_positions() == []
    assert db.closed_positions("book:t")[0]["close_reason"] == "kill_switch"
    data.prices["BTCUSDT"] = 130.0
    b.scan()
    assert b.executor.get_positions() == []


def test_books_are_always_paper_and_refuse_plumbing(db):
    base = RiskConfig(mode="live", books={"m": {"market": "crypto_majors", "symbols": ["BTCUSDT"]}})
    (b,) = build_books(base, db, {"crypto_majors": FakeBars({"BTCUSDT": RISING}, {})})
    assert isinstance(b.executor, PaperExecutor) and b.cfg.mode == "paper" and b.cfg.books == {}
    bad = RiskConfig(books={"m": {"market": "crypto_majors", "symbols": ["X"], "rules": {"live": {}}}})
    with pytest.raises(ValueError, match="may not override"):
        build_books(bad, db, {"crypto_majors": FakeBars({}, {})})
    with pytest.raises(KeyError):
        build_books(RiskConfig(books={"m": {"market": "forex", "symbols": ["X"]}}), db)


def test_a_failing_book_never_breaks_the_main_bot(settings, cfg, db, notifier):
    data = FakeBars({"BTCUSDT": RISING}, {"BTCUSDT": 130.0})
    cfg.books = {"m": {"market": "crypto_majors", "symbols": ["BTCUSDT"]}}
    rt, *_ = paper_runtime(settings, cfg, db, notifier)
    rt.orchestrator.books = build_books(cfg, db, {"crypto_majors": data})
    data.fail = True
    rt.orchestrator.tick_books()  # SourceError swallowed
    rt.orchestrator.books[0].scan = lambda: 1 / 0
    rt.orchestrator.tick_books()  # any exception swallowed
    rt.orchestrator.manage_once()  # the main loop never calls books


def test_dashboard_lists_books(settings, cfg, db, notifier):
    from fastapi.testclient import TestClient

    from meme_agents.app import create_app

    cfg.books = {"majors": {"market": "crypto_majors", "symbols": ["BTCUSDT"], "strategy": ST.model_dump()}}
    rt, *_ = paper_runtime(settings, cfg, db, notifier)
    rt.orchestrator.books = build_books(cfg, db, {"crypto_majors": FakeBars({"BTCUSDT": RISING}, {"BTCUSDT": 130.0})})
    rt.orchestrator.books[0].scan()
    with TestClient(create_app(rt, run_worker=False)) as client:
        (b,) = client.get("/api/state").json()["books"]
        assert b["name"] == "majors" and b["open_positions"] == 1 and b["symbols"] == ["BTC"]
        assert "Other markets" in client.get("/").text


# -- data sources (HTTP mocked) -------------------------------------------------
def _client(handler, base="https://x"):
    return ApiClient(base, 1000, transport=httpx.MockTransport(handler), max_retries=0)


def test_binance_returns_only_closed_bars():
    now_ms = int(utcnow().timestamp() // 3600 * 3600 * 1000)  # start of the current (forming) hour

    def handler(req):
        if req.url.path == "/api/v3/klines":
            rows = [[now_ms - 3600_000 * k, "1", "2", "0.5", str(10 - k), "0"] for k in (2, 1, 0)]
            return httpx.Response(200, json=rows)
        return httpx.Response(200, json={"symbol": "BTCUSDT", "price": "123.5"})

    src = BinanceBars(_client(handler))
    bars = src.bars("BTCUSDT", "1h", 10)
    assert [b.close for b in bars] == [8.0, 9.0]  # the forming bar (close 10) is dropped
    assert src.quotes(["BTCUSDT"])["BTCUSDT"].price_usd == 123.5
    assert src.display("ETHUSDT") == "ETH" and src.asset_class("BTCUSDT") == "crypto_major"


def test_yahoo_bars_skip_gaps_and_use_session_hours():
    now = int(utcnow().timestamp())
    payload = {"chart": {"result": [{
        "meta": {"regularMarketPrice": 300.5, "currentTradingPeriod": {"regular": {"start": now - 600, "end": now + 600}}},
        "timestamp": [now - 3 * 3600, now - 2 * 3600, now - 1800],
        "indicators": {"quote": [{"open": [1, None, 3], "high": [1, 2, 3], "low": [1, 2, 3], "close": [1, 2, 3]}]},
    }]}}
    src = YahooBars(_client(lambda req: httpx.Response(200, json=payload)))
    assert [b.close for b in src.bars("GLD", "1h", 10)] == [1.0]  # null gap skipped, forming bar dropped
    assert src.quotes(["GLD"])["GLD"].price_usd == 300.5
    assert src.is_open() is True
    assert src.asset_class("GLD") == "gold" and src.asset_class("SPY") == "etf"
    bad = YahooBars(_client(lambda req: httpx.Response(200, json={"chart": {"result": None}})))
    with pytest.raises(SourceError):
        bad.bars("GLD", "1h", 5)


# -- cbBTC on Solana via Jupiter quotes ---------------------------------------
from meme_agents.markets.jupiter_majors import TOKENS, USDC_MINT, JupiterMajors  # noqa: E402

CB = TOKENS["cbBTC"].mint


def jupiter_mock(buy_px=50_000.0, sell_px=49_900.0, fail=False):
    """USDC->cbBTC at buy_px, cbBTC->USDC at sell_px (USDC per BTC)."""
    seen = []

    def handler(req):
        if fail:
            return httpx.Response(400, json={"error": "no route"})
        q = dict(req.url.params)
        seen.append(q)
        amt = int(q["amount"])
        if q["inputMint"] == USDC_MINT and q["outputMint"] == CB:
            out = int(amt / 1e6 / buy_px * 1e8)
        elif q["inputMint"] == CB and q["outputMint"] == USDC_MINT:
            out = int(amt / 1e8 * sell_px * 1e6)
        else:
            return httpx.Response(400, json={"error": "unexpected pair"})
        return httpx.Response(200, json={"outAmount": str(out)})

    return _client(handler), seen


class FakeBinance:
    def __init__(self, series):
        self.series = series

    def bars(self, symbol, interval, limit):
        assert symbol == "BTCUSDT"  # signals come from the deep reference market
        return bars_from(self.series)[-limit:]


def test_jupiter_majors_prices_from_real_route_quotes():
    api, seen = jupiter_mock()
    m = JupiterMajors(api, FakeBinance(RISING))
    assert m.buy_price("cbBTC", 300) == pytest.approx(50_000, rel=1e-6)
    assert m.sell_price("cbBTC", 0.006) == pytest.approx(49_900, rel=1e-6)
    assert m.quotes(["cbBTC"])["cbBTC"].price_usd == pytest.approx(49_900, rel=1e-6)  # marks at the SELL side
    assert seen[0]["amount"] == "300000000" and seen[0]["outputMint"] == CB
    assert len(m.bars("cbBTC", "1h", 10)) == 10
    with pytest.raises(KeyError):
        m.token("DOGE")
    bad, _ = jupiter_mock(fail=True)
    with pytest.raises(SourceError):
        JupiterMajors(bad, FakeBinance(RISING)).buy_price("cbBTC", 100)


def test_cbbtc_book_buys_at_buy_quote_and_marks_at_sell_quote(db):
    api, seen = jupiter_mock(buy_px=50_000, sell_px=49_900)
    data = JupiterMajors(api, FakeBinance(RISING))
    from meme_agents.shadow import shadow_config

    rules = {"max_position_pct": 30, "max_open_positions": 1, "stop_loss_pct": 4, "take_profit_pct": 0,
             "paper": {"fee_pct": 0, "network_fee_quote": 0, "platform_fee_pct": 0.1, "platform_fee_pct_new_token": 0.1,
                       "network_fee_pct": 0, "base_slippage_pct": 0, "impact_multiplier": 0}}
    spec = BookSpec(market="solana_majors", symbols=["cbBTC"], strategy=ST, rules=rules)
    b = MarketBook("cb", spec, shadow_config(RiskConfig(), "cb", rules), db, data, clock=lambda: 0.0)
    b.scan()
    (pos,) = b.executor.get_positions()
    assert pos.entry_price == pytest.approx(50_000) and pos.symbol == "cbBTC"
    assert any(q["amount"] == str(int(pos.cost * 1e6)) for q in seen)  # buy quote sized to the real trade
    b.manage()
    p2 = b.executor.get_positions()[0]
    assert p2.last_price == pytest.approx(49_900, rel=1e-6)  # marked where it could actually be sold
    assert db.trade(pos.trade_id)["venue"] == "solana"


# -- paper shorts ---------------------------------------------------------------
def short_book(db, data, borrow=0.0, **rules):
    from meme_agents.shadow import shadow_config

    rules = {"max_position_pct": 30, "max_open_positions": 1, "stop_loss_pct": 4, "take_profit_pct": 0,
             "trailing_stop_pct": 5, "trailing_activate_pct": 4, "trailing_floor_pct": 1,
             "paper": {"fee_pct": 0, "network_fee_quote": 0, "platform_fee_pct": 0, "platform_fee_pct_new_token": 0,
                       "network_fee_pct": 0, "base_slippage_pct": 0, "impact_multiplier": 0}, **rules}
    spec = BookSpec(market="crypto_majors", symbols=list(data.series), strategy=ST, rules=rules, side="short",
                    borrow_fee_pct_per_hour=borrow)
    return MarketBook("sh", spec, shadow_config(RiskConfig(), "sh", rules), db, data, clock=lambda: 0.0)


def test_short_signal_mirrors_long():
    assert entry_signal(bars_from(FALLING), ST, "short")[0]
    assert not entry_signal(bars_from(RISING), ST, "short")[0]
    assert "SHORT" in entry_signal(bars_from(FALLING), ST, "short")[1]["reason"]
    assert trend_broken(bars_from(RISING), ST, "short") and not trend_broken(bars_from(FALLING), ST, "short")


def test_short_profits_when_price_falls_exactly_like_a_short(db):
    data = FakeBars({"BTCUSDT": FALLING}, {"BTCUSDT": 100.0})
    b = short_book(db, data)
    b.scan()
    (pos,) = b.executor.get_positions()
    assert pos.entry_price == pytest.approx(100.0) and pos.cost == pytest.approx(300, rel=0.01)
    assert "mirror" in db.trade(pos.trade_id)["candidate_json"]
    data.prices["BTCUSDT"] = 97.0  # price -3% -> short +3%
    b.manage()
    p = b.executor.get_positions()[0]
    assert p.last_price == pytest.approx(103.0)  # mirror: 2*100 - 97
    assert b.executor.get_equity().equity == pytest.approx(1000 + 0.03 * 300, rel=1e-6)


def test_short_stop_loss_when_price_rises(db):
    data = FakeBars({"BTCUSDT": FALLING}, {"BTCUSDT": 100.0})
    b = short_book(db, data)
    b.scan()
    data.prices["BTCUSDT"] = 104.5  # +4.5% against the short, SL is 4%
    b.manage()
    assert b.executor.get_positions() == []
    closed = db.closed_positions("book:sh")[0]
    assert closed["close_reason"] == "sl" and closed["pnl"] == pytest.approx(-0.045 * 300, rel=0.01)


def test_short_trend_exit_and_borrow_fee(db, monkeypatch):
    data = FakeBars({"BTCUSDT": FALLING}, {"BTCUSDT": 100.0})
    b = short_book(db, data, borrow=0.01)  # 0.01% of entry per hour
    b.scan()
    pos = b.executor.get_positions()[0]
    later = pos.opened_at + timedelta(hours=10)
    monkeypatch.setattr("meme_agents.books.utcnow", lambda: later)
    b.manage()  # price unchanged: only 10h of borrow (0.1%) is lost
    assert b.executor.get_positions()[0].last_price == pytest.approx(100.0 - 0.1)
    data.series["BTCUSDT"] = RISING
    b.scan()
    assert db.closed_positions("book:sh")[0]["close_reason"] == "scanner_invalidated"


def test_short_entry_fills_below_the_sell_price_with_slippage(db):
    data = FakeBars({"BTCUSDT": FALLING}, {"BTCUSDT": 100.0})
    b = short_book(db, data, paper={"fee_pct": 0, "network_fee_quote": 0, "platform_fee_pct": 0,
                                    "platform_fee_pct_new_token": 0, "network_fee_pct": 0,
                                    "base_slippage_pct": 0.5, "impact_multiplier": 0})
    b.scan()
    assert b.executor.get_positions()[0].entry_price == pytest.approx(99.5)  # sold 0.5% worse, not better


# -- live borrow rate for paper shorts ------------------------------------------
class RatedBars(FakeBars):
    """FakeBars plus a settable live short-borrow rate (None = the venue fails)."""

    rate: float | None = 0.01

    def short_borrow_pct_per_hour(self, sym):
        if self.rate is None:
            raise SourceError("perps down")
        return self.rate


def _at(monkeypatch, t):
    monkeypatch.setattr("meme_agents.books.utcnow", lambda: t)


def test_short_borrow_integrates_changing_live_rate_and_survives_restart(db, monkeypatch):
    data = RatedBars({"BTCUSDT": FALLING}, {"BTCUSDT": 100.0})
    b = short_book(db, data, borrow=5.0)  # config fallback deliberately huge: must NOT be used
    b.scan()
    pos = b.executor.get_positions()[0]
    facts = db.trade(pos.trade_id)["candidate_json"]
    assert '"borrow_pct_per_hour_at_entry": 0.01' in facts and '"borrow_rate_source": "live"' in facts
    t0 = pos.opened_at
    _at(monkeypatch, t0 + timedelta(hours=10))
    b.manage()  # 10h at 0.01%/h = 0.1
    assert b.executor.get_positions()[0].last_price == pytest.approx(99.9)
    data.rate = 0.02
    b2 = short_book(db, data, borrow=5.0)  # "restart": a new book object on the same DB
    _at(monkeypatch, t0 + timedelta(hours=15))
    b2.manage()  # + 5h at 0.02%/h = 0.1 more
    assert b2.executor.get_positions()[0].last_price == pytest.approx(99.8)
    st = b2.borrow_state(pos.id)
    assert st["rate"] == 0.02 and st["source"] == "live" and st["accrued"] == pytest.approx(0.2)


def test_short_borrow_falls_back_to_last_seen_then_config(db, monkeypatch):
    data = RatedBars({"BTCUSDT": FALLING}, {"BTCUSDT": 100.0})
    data.rate = None  # venue down from the start: config rate
    b = short_book(db, data, borrow=0.03)
    b.scan()
    pos = b.executor.get_positions()[0]
    assert '"borrow_rate_source": "config"' in db.trade(pos.trade_id)["candidate_json"]
    _at(monkeypatch, pos.opened_at + timedelta(hours=1))
    b.manage()
    assert b.borrow_state(pos.id)["source"] == "config"
    data.rate = 0.01
    _at(monkeypatch, pos.opened_at + timedelta(hours=2))
    b.manage()
    data.rate = None  # down again: keep the last live rate, not the config one
    _at(monkeypatch, pos.opened_at + timedelta(hours=3))
    b.manage()
    st = b.borrow_state(pos.id)
    assert st["source"] == "last_seen" and st["rate"] == 0.01
    assert st["accrued"] == pytest.approx(0.03 + 0.01 + 0.01)


def test_jupiter_perps_short_borrow_rate_parsing():
    def handler(req):
        assert req.url.path.endswith("/pool-info") and req.url.params["mint"] == TOKENS["cbBTC"].perp_mint
        return httpx.Response(200, json={"shortBorrowRatePercent": "0.0005", "longBorrowRatePercent": "0.0014"})

    api, _ = jupiter_mock()
    m = JupiterMajors(api, FakeBinance(RISING), perps=_client(handler))
    assert m.short_borrow_pct_per_hour("cbBTC") == pytest.approx(0.0005)
    bad = JupiterMajors(api, FakeBinance(RISING), perps=_client(lambda r: httpx.Response(200, json={"x": 1})))
    with pytest.raises(SourceError):
        bad.short_borrow_pct_per_hour("cbBTC")
    absurd = JupiterMajors(api, FakeBinance(RISING),
                           perps=_client(lambda r: httpx.Response(200, json={"shortBorrowRatePercent": "5"})))
    with pytest.raises(SourceError):
        absurd.short_borrow_pct_per_hour("cbBTC")
    with pytest.raises(SourceError):
        JupiterMajors(api, FakeBinance(RISING)).short_borrow_pct_per_hour("cbBTC")  # no perps client
