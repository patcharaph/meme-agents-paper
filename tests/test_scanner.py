from datetime import timedelta

import httpx
import pytest

from conftest import FakeSource, load_fixture, make_candidate
from meme_agents.models import utcnow
from meme_agents.config import ScannerConfig
from meme_agents.http import ApiClient, SourceError
from meme_agents.scanner.base import SourceRegistry, default_registry
from meme_agents.scanner.dexscreener import SOL_MINT, DexScreenerPriceFeed
from meme_agents.scanner.geckoterminal import GECKO_BASE, GeckoTerminalSource, parse_pools
from meme_agents.scanner.scanner import Scanner


def fixture_transport(routes: dict[str, object]):
    def handler(request: httpx.Request):
        for frag, body in routes.items():
            if frag in request.url.path:
                return httpx.Response(200, json=body)
        return httpx.Response(404, json={"error": "nope"})
    return httpx.MockTransport(handler)


def test_geckoterminal_fixture_parses_to_candidates():
    cands = parse_pools(load_fixture("geckoterminal_new_pools.json"), "solana", "geckoterminal_new")
    assert len(cands) == 4
    c = cands[0]
    assert c.chain == "solana" and c.mint and not c.mint.startswith("solana_")
    assert c.price_usd > 0 and c.liquidity_usd > 0
    assert c.pool_created_at is not None and c.pool_created_at.tzinfo is not None
    assert set(c.volume_usd) >= {"m5", "h1", "h6", "h24"}


def test_geckoterminal_source_over_http_with_fixture():
    client = ApiClient(GECKO_BASE, per_second=1000, transport=fixture_transport(
        {"new_pools": load_fixture("geckoterminal_new_pools.json"),
         "trending_pools": load_fixture("geckoterminal_trending_pools.json")}))
    assert len(GeckoTerminalSource(client, "new_pools").fetch()) == 4
    assert len(GeckoTerminalSource(client, "trending_pools").fetch()) == 4


def test_dexscreener_price_feed_picks_most_liquid_pair():
    client = ApiClient("https://api.dexscreener.com", per_second=1000,
                       transport=fixture_transport({"/tokens/v1/": load_fixture("dexscreener_tokens_sol.json")}))
    feed = DexScreenerPriceFeed(client)
    q = feed.quotes([SOL_MINT])[SOL_MINT]
    pairs = load_fixture("dexscreener_tokens_sol.json")
    assert q.liquidity_usd == max(p["liquidity"]["usd"] for p in pairs if p["baseToken"]["address"] == SOL_MINT)
    assert feed.sol_usd() > 0


def test_dexscreener_price_feed_skips_pairs_without_liquidity():
    dead = {"chainId": "solana", "baseToken": {"address": "DEAD"}, "priceUsd": "0.00002449", "liquidity": {"usd": 0}}
    no_field = {"chainId": "solana", "baseToken": {"address": "NOLIQ"}, "priceUsd": "0.5"}
    ok = {"chainId": "solana", "baseToken": {"address": "OK"}, "priceUsd": "0.0001847",
          "liquidity": {"usd": 27820.93}}
    client = ApiClient("https://api.dexscreener.com", per_second=1000,
                       transport=fixture_transport({"/tokens/v1/": [dead, no_field, ok]}))
    out = DexScreenerPriceFeed(client).quotes(["DEAD", "NOLIQ", "OK"])
    assert set(out) == {"OK"} and out["OK"].liquidity_usd == 27820.93


def test_registry_accepts_a_new_source_without_touching_the_pipeline():
    reg = SourceRegistry()
    fake = FakeSource([make_candidate(mint="M1")], name="my_new_source")
    reg.register("my_new_source", lambda **deps: fake)
    sources = reg.build(["my_new_source"])
    res = Scanner(sources, ScannerConfig(min_age_minutes=0)).scan()
    assert [c.mint for c in res.candidates] == ["M1"]


def test_default_registry_has_free_sources_and_rejects_unknown():
    reg = default_registry()
    assert {"geckoterminal_new", "geckoterminal_trending", "dexscreener_search"} <= set(reg.names())
    with pytest.raises(KeyError):
        reg.build(["nope"])


def test_scanner_filters_by_config_and_flags_signals():
    cfg = ScannerConfig(min_age_minutes=5, max_age_minutes=120, min_liquidity_usd=20_000, min_volume_h1_usd=10_000,
                        min_txns_h1=50, volume_spike_ratio=2.0)
    good_new = make_candidate(mint="new", age_min=30)
    old_spike = make_candidate(mint="spike", age_min=5000, vol_h1=50_000, vol_h6=60_000)  # ratio 5
    old_flat = make_candidate(mint="flat", age_min=5000, vol_h1=10_000, vol_h6=60_000)  # ratio 1
    thin = make_candidate(mint="thin", liquidity=1_000)
    too_young = make_candidate(mint="young", age_min=1)
    other_chain = make_candidate(mint="eth", chain="ethereum")
    res = Scanner([FakeSource([good_new, old_spike, old_flat, thin, too_young, other_chain])], cfg).scan()
    assert {c.mint for c in res.candidates} == {"new", "spike"}
    why = {c.mint: w for c, w in res.filtered}
    assert "neither new nor volume spike" in why["flat"]
    assert "liquidity" in why["thin"]
    assert "age" in why["young"]
    assert "risk checker" in why["eth"]
    assert any(s.startswith("volume_spike") for s in next(c for c in res.candidates if c.mint == "spike").signals)


def test_scanner_skips_failed_source_and_keeps_going():
    res = Scanner([FakeSource(error="HTTP 429"), FakeSource([make_candidate(mint="ok")], name="b")],
                  ScannerConfig(min_age_minutes=0)).scan()
    assert res.source_errors == {"fake": "HTTP 429"}
    assert [c.mint for c in res.candidates] == ["ok"]


def test_scanner_cooldown_and_held():
    c = make_candidate(mint="X")
    from meme_agents.models import utcnow
    s = Scanner([FakeSource([c])], ScannerConfig(min_age_minutes=0), last_seen=lambda m: utcnow())
    assert s.scan().candidates == []
    s = Scanner([FakeSource([c])], ScannerConfig(min_age_minutes=0), is_held=lambda m: True)
    assert s.scan().candidates == []


def test_api_client_retries_429_then_succeeds_and_caches():
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "0"})
        return httpx.Response(200, json={"ok": True})

    slept = []
    c = ApiClient("https://x", per_second=1000, cache_ttl_s=60, transport=httpx.MockTransport(handler),
                  sleep=slept.append)
    assert c.get_json("/a") == {"ok": True}
    assert c.get_json("/a") == {"ok": True}  # cached
    assert calls["n"] == 2


def test_api_client_gives_up_with_source_error():
    c = ApiClient("https://x", per_second=1000, transport=httpx.MockTransport(lambda r: httpx.Response(503)),
                  max_retries=2, sleep=lambda s: None)
    with pytest.raises(SourceError):
        c.get_json("/a")


def test_old_pool_needs_a_bigger_spike_than_a_new_pool():
    cfg = ScannerConfig(min_age_minutes=0, max_age_minutes=1440, volume_spike_ratio=2.0, old_pool_min_spike_ratio=3.0)
    new_small = make_candidate(mint="new", age_min=60, vol_h1=12_000, vol_h6=30_000)  # ratio 2.4, new pool
    old_small = make_candidate(mint="old", age_min=60 * 24 * 40, vol_h1=12_000, vol_h6=30_000)  # ratio 2.4
    old_big = make_candidate(mint="big", age_min=60 * 24 * 40, vol_h1=50_000, vol_h6=60_000)  # ratio 5
    res = Scanner([FakeSource([new_small, old_small, old_big])], cfg).scan()
    assert {c.mint for c in res.candidates} == {"new", "big"}
    assert dict((c.mint, w) for c, w in res.filtered)["old"] == "old pool spike x2.4 < x3.0"


def test_no_rebuy_after_stop_loss_within_cooldown():
    c = make_candidate(mint="M")
    cfg = ScannerConfig(min_age_minutes=0, candidate_cooldown_minutes=120, stop_loss_cooldown_minutes=1440)
    stopped_3h_ago = lambda m: utcnow() - timedelta(hours=3)  # noqa: E731 - past the normal 120m cooldown
    res = Scanner([FakeSource([c])], cfg, last_stopped=stopped_3h_ago).scan()
    assert not res.candidates and "stop-loss cooldown" in res.filtered[0][1]
    stopped_25h_ago = lambda m: utcnow() - timedelta(hours=25)  # noqa: E731
    assert Scanner([FakeSource([c])], cfg, last_stopped=stopped_25h_ago).scan().candidates
    cfg.stop_loss_cooldown_minutes = 0  # disabled
    assert Scanner([FakeSource([c])], cfg, last_stopped=stopped_3h_ago).scan().candidates


def test_new_pool_pace_and_mint_suffix_filters():
    now = utcnow()
    cfg = ScannerConfig(new_pool_min_m5_pace=1.0, new_pool_mint_suffix="pump")
    sc = Scanner([], cfg)

    def cand(mint, m5, vol_h1=50_000.0, vol_h6=300_000.0):
        c = make_candidate(mint=mint, vol_h1=vol_h1, vol_h6=vol_h6)
        if m5 is not None:
            c.volume_usd["m5"] = m5
        return c

    assert sc.check(cand("Apump", m5=5_000), now) == (True, "")  # pace 5000*12/50000 = 1.2
    ok, why = sc.check(cand("Bpump", m5=2_000), now)  # pace 0.48: slowing
    assert not ok and "pace" in why
    ok, why = sc.check(cand("Cxyz", m5=5_000), now)
    assert not ok and "pump" in why
    ok, why = sc.check(cand("Dpump", m5=None), now)
    assert not ok and "no 5m volume" in why
    # a new pool that is also spiking enters as before (filters only apply to new_pool-only entries)
    assert sc.check(cand("Exyz", m5=100, vol_h1=50_000, vol_h6=60_000), now) == (True, "")
    # off by default
    assert Scanner([], ScannerConfig()).check(cand("Fxyz", m5=0), now) == (True, "")


def test_only_pools_quoted_in_allowed_tokens_pass():
    # #38: CALYPSO's pool was quoted in ANT (another meme coin) and had no USD price after the buy
    cfg = ScannerConfig(min_age_minutes=0, allowed_quote_mints=[SOL_MINT])
    sol = make_candidate(mint="SOLPAIR")
    meme = make_candidate(mint="MEMEPAIR", quote_mint="ANTmint")
    unknown = make_candidate(mint="UNKNOWN", quote_mint=None)
    res = Scanner([FakeSource([sol, meme, unknown])], cfg).scan()
    assert [c.mint for c in res.candidates] == ["SOLPAIR"]
    assert Scanner([], cfg).check(meme, utcnow())[1] == "pool quoted in ANTmint, not an allowed quote token"
    # empty list = filter off
    off = Scanner([FakeSource([make_candidate(mint="M2", quote_mint="ANTmint")])], ScannerConfig(min_age_minutes=0))
    assert [c.mint for c in off.scan().candidates] == ["M2"]


def test_sources_read_the_quote_token():
    cands = parse_pools(load_fixture("geckoterminal_new_pools.json"), "solana", "geckoterminal_new")
    assert cands[0].quote_mint == SOL_MINT
    from meme_agents.scanner.dexscreener import pair_to_candidate

    p = {"chainId": "solana", "baseToken": {"address": "X"}, "quoteToken": {"address": "ANTmint"}, "priceUsd": "1"}
    assert pair_to_candidate(p, "s").quote_mint == "ANTmint"


def _gecko_tokens(*rows):
    return {"data": [{"attributes": {"address": a, "price_usd": p, "total_reserve_in_usd": r}} for a, p, r in rows]}


def test_gecko_fallback_prices_only_the_mints_dexscreener_left_out():
    # #38: CALYPSO's pool is quoted in another meme coin, so DexScreener has no USD price for it
    from meme_agents.scanner.geckoterminal import GeckoTerminalPriceFeed

    calypso = {"chainId": "solana", "baseToken": {"address": "CALYPSO"}, "priceUsd": None, "liquidity": None}
    ok = {"chainId": "solana", "baseToken": {"address": "OK"}, "priceUsd": "0.5", "liquidity": {"usd": 30000}}
    dex = ApiClient("https://api.dexscreener.com", per_second=1000,
                    transport=fixture_transport({"/tokens/v1/": [calypso, ok]}))
    seen = []

    def gecko_route(request: httpx.Request):
        seen.append(request.url.path)
        return httpx.Response(200, json=_gecko_tokens(("CALYPSO", "0.000245", "36464.0"), ("DEAD", "0.1", "0")))

    gecko = ApiClient("https://api.geckoterminal.com/api/v2", per_second=1000,
                      transport=httpx.MockTransport(gecko_route))
    out = DexScreenerPriceFeed(dex, fallback=GeckoTerminalPriceFeed(gecko)).quotes(["CALYPSO", "OK", "DEAD"])
    assert out["OK"].price_usd == 0.5  # DexScreener still wins where it has a price
    assert out["CALYPSO"].price_usd == 0.000245 and out["CALYPSO"].liquidity_usd == 36464.0
    assert "DEAD" not in out  # no liquidity: no price, as with DexScreener
    assert seen == ["/api/v2/networks/solana/tokens/multi/CALYPSO,DEAD"]


def test_gecko_fallback_failure_keeps_the_dexscreener_prices():
    from meme_agents.scanner.geckoterminal import GeckoTerminalPriceFeed

    ok = {"chainId": "solana", "baseToken": {"address": "OK"}, "priceUsd": "0.5", "liquidity": {"usd": 30000}}
    dex = ApiClient("https://api.dexscreener.com", per_second=1000,
                    transport=fixture_transport({"/tokens/v1/": [ok]}))
    gecko = ApiClient("https://api.geckoterminal.com/api/v2", per_second=1000,
                      transport=fixture_transport({"/tokens/multi/": {"unexpected": True}}))
    out = DexScreenerPriceFeed(dex, fallback=GeckoTerminalPriceFeed(gecko)).quotes(["OK", "GONE"])
    assert set(out) == {"OK"}


def _feed_with(dex_pairs, gecko_rows, thin=1000):
    from meme_agents.scanner.geckoterminal import GeckoTerminalPriceFeed

    dex = ApiClient("https://api.dexscreener.com", per_second=1000,
                    transport=fixture_transport({"/tokens/v1/": dex_pairs}))
    gecko = ApiClient("https://api.geckoterminal.com/api/v2", per_second=1000,
                      transport=fixture_transport({"/tokens/multi/": _gecko_tokens(*gecko_rows)}))
    return DexScreenerPriceFeed(dex, fallback=GeckoTerminalPriceFeed(gecko), thin_liquidity_usd=thin)


def test_thin_pool_price_is_replaced_by_a_better_backed_one():
    # #38: ULTIMA, DexScreener had only a ~$50 pool at 0.0000867; GeckoTerminal 0.0000127 on ~$4,090
    thin = {"chainId": "solana", "baseToken": {"address": "ULTIMA"}, "priceUsd": "0.0000867", "liquidity": {"usd": 50}}
    out = _feed_with([thin], [("ULTIMA", "0.0000127", "4090")]).quotes(["ULTIMA"])
    assert out["ULTIMA"].price_usd == 0.0000127 and out["ULTIMA"].liquidity_usd == 4090


def test_thin_pool_price_is_kept_after_a_real_rug():
    # every pool is thin after a rug: the low price must stay so the stop loss fires
    rugged = {"chainId": "solana", "baseToken": {"address": "RUG"}, "priceUsd": "0.00001", "liquidity": {"usd": 300}}
    out = _feed_with([rugged], [("RUG", "0.0002", "120")]).quotes(["RUG"])
    assert out["RUG"].price_usd == 0.00001


def test_thick_pool_is_not_cross_checked():
    ok = {"chainId": "solana", "baseToken": {"address": "OK"}, "priceUsd": "0.5", "liquidity": {"usd": 30000}}
    out = _feed_with([ok], [("OK", "9.9", "99999")]).quotes(["OK"])
    assert out["OK"].price_usd == 0.5
