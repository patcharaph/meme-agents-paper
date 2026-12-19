from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from meme_agents.alerts import MultiNotifier
from meme_agents.config import RiskConfig, Settings
from meme_agents.db import Database
from meme_agents.http import SourceError
from meme_agents.models import Candidate, Quote, utcnow

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def make_candidate(mint="MintAAA", symbol="AAA", price=1.0, liquidity=100_000.0, vol_h1=50_000.0, vol_h6=60_000.0,
                   txns=500, age_min=60.0, source="fake", chain="solana",
                   quote_mint="So11111111111111111111111111111111111111112") -> Candidate:
    return Candidate(
        chain=chain, mint=mint, pair=f"pair-{mint}", symbol=symbol, source=source, price_usd=price,
        liquidity_usd=liquidity, volume_usd={"h1": vol_h1, "h6": vol_h6}, txns_h1=txns,
        pool_created_at=utcnow() - timedelta(minutes=age_min), quote_mint=quote_mint,
    )


def clean_report(**over) -> dict:
    r = {
        "mint": "MintAAA", "score_normalised": 5, "mintAuthority": None, "freezeAuthority": None, "rugged": False,
        "risks": [], "totalMarketLiquidity": 200_000,
        "topHolders": [{"address": "h1", "owner": "o1", "pct": 5.0}, {"address": "h2", "owner": "o2", "pct": 4.0}],
        "knownAccounts": {},
    }
    r.update(over)
    return r


class FakeSource:
    def __init__(self, items=None, name="fake", error: str | None = None):
        self.items = items or []
        self.name = name
        self.error = error

    def fetch(self):
        if self.error:
            raise SourceError(self.error)
        return list(self.items)


class FakePriceFeed:
    def __init__(self, prices: dict[str, float] | None = None, liquidity: float = 100_000.0, down: bool = False):
        self.prices = prices or {}
        self.liquidity = liquidity
        self.down = down

    def quotes(self, mints):
        if self.down:
            raise SourceError("price feed down")
        return {m: Quote(mint=m, price_usd=self.prices[m], liquidity_usd=self.liquidity) for m in mints
                if m in self.prices}

    def sol_usd(self):
        return 100.0


class FakeRugClient:
    def __init__(self, reports: dict[str, dict] | None = None, default: dict | None = None, down: bool = False):
        self.reports = reports or {}
        self.default = default if default is not None else clean_report()
        self.down = down
        self.calls: list[str] = []

    def report(self, mint):
        self.calls.append(mint)
        if self.down:
            raise SourceError("rugcheck down")
        return self.reports.get(mint, self.default)


class RecordingChannel:
    name = "recording"

    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    def deliver(self, kind, text):
        self.sent.append((kind, text))


@pytest.fixture
def db():
    d = Database(":memory:")
    yield d
    d.close()


@pytest.fixture
def cfg() -> RiskConfig:
    c = RiskConfig()
    c.scanner.min_age_minutes = 0
    c.scan_interval_s = 1
    return c


@pytest.fixture
def channel():
    return RecordingChannel()


@pytest.fixture
def notifier(channel):
    return MultiNotifier([channel])


@pytest.fixture
def settings(tmp_path) -> Settings:
    # _env_file=None: never read a developer's real .env during tests
    return Settings(_env_file=None, CONFIG_PATH=tmp_path / "none.yaml", DB_PATH=tmp_path / "t.db",
                    REPORTS_DIR=tmp_path / "reports", RUN_WORKER=False)
