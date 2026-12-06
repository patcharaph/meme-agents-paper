from conftest import FakePriceFeed, FakeRugClient, FakeSource
from meme_agents.agents.rugcheck import RugCheckClient
from meme_agents.runtime import build_runtime
from meme_agents.scanner.base import SourceRegistry


def paper_runtime(settings, cfg, db, notifier, candidates=(), prices=None, rug=None, feed=None, source=None):
    cfg.scanner.sources = ["fake"]
    reg = SourceRegistry()
    src = source or FakeSource(list(candidates))
    reg.register("fake", lambda **d: src)
    feed = feed or FakePriceFeed(prices or {})
    rt = build_runtime(settings, cfg, db=db, registry=reg, price_feed=feed,
                       rugcheck_client=rug or FakeRugClient(), notifier=notifier)
    return rt, src, feed
