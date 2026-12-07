"""Market adapters (issue #7): the meme coin wiring is the first adapter; new markets stay paper-only."""

import sqlite3
from dataclasses import dataclass

import pytest

from conftest import FakePriceFeed, FakeRugClient, FakeSource, make_candidate
from helpers import paper_runtime
from meme_agents.config import RiskConfig, Settings
from meme_agents.db import Database
from meme_agents.markets import EntryGate, MarketAdapter, MarketRegistry, default_markets
from meme_agents.markets.meme_solana import MemeSolanaMarket
from meme_agents.runtime import build_runtime
from meme_agents.safety import LIVE_APPROVED_MARKETS, static_live_problems
from meme_agents.scanner.base import SourceRegistry


def test_default_market_is_meme_solana_and_conforms(cfg):
    assert RiskConfig().market == "meme_solana"
    reg = SourceRegistry()
    reg.register("fake", lambda **d: FakeSource())
    cfg.scanner.sources = ["fake"]
    m = default_markets().build("meme_solana", cfg=cfg, registry=reg, price_feed=FakePriceFeed(),
                                rugcheck_client=FakeRugClient())
    assert isinstance(m, MemeSolanaMarket) and isinstance(m, MarketAdapter) and isinstance(m.gate, EntryGate)
    assert (m.asset_class, m.venue, m.gate.name) == ("crypto_meme", "solana", "rug_check")
    assert m.is_open()
    with pytest.raises(KeyError, match="unknown market"):
        default_markets().build("stocks_set", cfg=cfg)


def test_runtime_uses_the_adapter_and_tags_trades(settings, cfg, db, notifier):
    rt, *_ = paper_runtime(settings, cfg, db, notifier, [make_candidate(mint="A")], prices={"A": 1.0})
    assert rt.market.name == "meme_solana" and rt.orchestrator.gate is rt.market.gate is rt.orchestrator.rug
    rt.orchestrator.scan_once()
    (t,) = db.query("SELECT asset_class, venue FROM trades")
    (p,) = db.query("SELECT asset_class FROM positions")
    assert (t["asset_class"], t["venue"], p["asset_class"]) == ("crypto_meme", "solana", "crypto_meme")


@dataclass
class ClosedMarket:
    """A stand-in for a future market with trading hours (e.g. stocks) that is currently closed."""
    sources: list
    price_feed: object
    gate: object
    name: str = "test_closed"
    asset_class: str = "equity"
    venue: str = "TEST"

    def is_open(self, now=None):
        return False


class FailGate:
    name = "fail"

    def check(self, c):
        raise AssertionError("a closed market must not reach the entry gate")


def test_closed_market_skips_scan_but_still_manages_positions(settings, cfg, db, notifier):
    src = FakeSource([make_candidate(mint="A", symbol="AAA")])
    markets = MarketRegistry()
    markets.register("test_closed", lambda **d: ClosedMarket([src], FakePriceFeed({"A": 1.0}), FailGate()))
    cfg.market = "test_closed"
    rt = build_runtime(settings, cfg, db=db, notifier=notifier, markets=markets)
    rt.orchestrator.scan_once()
    assert not db.query("SELECT 1 FROM trades")
    assert any("closed: scan skipped" in e["message"] for e in db.recent_events())
    rt.orchestrator.manage_once()  # exits/marks keep running while the market is closed
    assert db.query("SELECT 1 FROM equity_snapshots")


def test_live_refuses_market_not_approved_by_owner(tmp_path):
    settings = Settings(_env_file=None, LIVE_CONFIRM="yes")
    cfg = RiskConfig(mode="live", market="stocks_set")
    problems = static_live_problems(settings, cfg)
    assert any("paper-only" in p and "stocks_set" in p for p in problems)
    assert "meme_solana" in LIVE_APPROVED_MARKETS
    assert not any("paper-only" in p for p in static_live_problems(settings, RiskConfig(mode="live")))


def test_old_database_is_migrated(tmp_path):
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT, mode TEXT NOT NULL, mint TEXT NOT NULL,
            symbol TEXT, pair TEXT, source TEXT, state TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, candidate_json TEXT, rug_json TEXT, size_quote REAL, reject_reason TEXT,
            close_reason TEXT, reason_text TEXT);
        INSERT INTO trades(mode,mint,state,created_at,updated_at) VALUES('paper','M','CLOSED','t','t');
        CREATE TABLE positions (id INTEGER PRIMARY KEY AUTOINCREMENT, trade_id INTEGER NOT NULL, mode TEXT NOT NULL,
            mint TEXT NOT NULL, symbol TEXT, pair TEXT, qty REAL NOT NULL, entry_price REAL NOT NULL,
            cost REAL NOT NULL, opened_at TEXT NOT NULL, high_water REAL NOT NULL, last_price REAL NOT NULL,
            liquidity_usd REAL DEFAULT 0, status TEXT NOT NULL DEFAULT 'open', closed_at TEXT, exit_price REAL,
            proceeds REAL, pnl REAL, close_reason TEXT);
        INSERT INTO positions(trade_id,mode,mint,qty,entry_price,cost,opened_at,high_water,last_price)
            VALUES(1,'paper','M',1,1,1,'2026-12-01T00:00:00+00:00',1,1);
    """)
    con.commit()
    con.close()
    db = Database(path)
    assert db.query("SELECT asset_class, venue FROM trades") == [{"asset_class": "crypto_meme", "venue": "solana"}]
    assert db.query("SELECT asset_class FROM positions") == [{"asset_class": "crypto_meme"}]
    db.close()
