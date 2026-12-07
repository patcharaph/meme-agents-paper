# Multi-asset design (issue #7)

> **สรุปสั้น:** รอบนี้แยกส่วนที่ผูกกับ meme coin ออกมาเป็น *market adapter* ตัวแรก (`meme_solana`) โดยพฤติกรรมเดิมไม่เปลี่ยน
> เพิ่มฟิลด์ `asset_class` / `venue` ใน trade และ position และล็อกไว้ในโค้ดว่า market ใหม่ทุกตัวใช้ได้แค่ paper mode
> จนกว่าคุณเป้จะอนุมัติเป็นลายลักษณ์อักษรและเพิ่มชื่อเข้า `safety.LIVE_APPROVED_MARKETS` เอง
> ส่วนที่ยังไม่ทำ (risk กลางข้ามหลาย market, หลาย market ในพอร์ตเดียว, broker ใหม่) อยู่ใน "Next rounds" ด้านล่าง

## Goal

Keep the agent pipeline (scan → entry gate → size → execute → manage exits → log) independent of what is
being traded, so new asset classes (major crypto, stocks, ETFs, gold, FX) can be added as plug-ins without
touching the orchestrator, sizer, exit rules, kill switch, logger or dashboard.

## Layers

| Layer | Owns | Shared or per market | Where |
|---|---|---|---|
| **Market adapter** | candidate sources, price feed for held positions, asset-specific entry gate, market hours | per market | `markets/` |
| **Executor** | orders, fills, fees, slippage model, cash/equity | per venue (paper is generic) | `executors/` |
| **Sizer** | position size from equity and caps | shared | `agents/sizer.py` |
| **Risk** | SL / TP / trailing / timeout, daily and total kill switch | shared | `risk.py` |
| **Live gate** | hard ceilings, approved markets, secrets present | shared, with per-venue checks | `safety.py` |
| **Logger / DB / dashboard** | trade log, positions, equity, reasons | shared, tagged by `asset_class` | `trade_logger.py`, `db.py`, `app.py` |

### `MarketAdapter` (src/meme_agents/markets/base.py)

```python
class MarketAdapter(Protocol):
    name: str            # config key: config.yaml `market:`
    asset_class: str     # stored on every trade/position, e.g. "crypto_meme", "crypto_major", "equity", "fx"
    venue: str           # chain or exchange, e.g. "solana", "SET", "binance"
    sources: list[ScannerSource]
    price_feed: PriceFeed
    gate: EntryGate      # check(candidate) -> verdict(passed, reasons, facts); raise SourceError = no trade
    def is_open(self, now=None) -> bool
```

Adapters are registered by name in a `MarketRegistry` (same pattern as the scanner `SourceRegistry`).
`build_runtime` builds the adapter named by `config.yaml: market:` and hands its parts to the orchestrator.

When `is_open()` is false the orchestrator skips **entries** only; marking, exits and the kill switch keep
running, so positions held into a market close are still managed.

### Strategy per asset class

Today the "strategy" is the scanner filters plus the entry gate plus the shared exit rules in `config.yaml`.
A new market supplies its own sources and gate (e.g. a momentum screen for major crypto, a trend filter
for ETFs). The exit-rule numbers will need to be per market, because a 15 % stop suits meme coins but not
FX; see *Next rounds*.

## Data model

* `trades.asset_class` (default `crypto_meme`) and `trades.venue` (existing rows backfilled to `solana`)
* `positions.asset_class`, copied from its trade when the position row is inserted, so executors do not change
* `Candidate.asset_class` is set by the adapter's sources (default `crypto_meme`)

Old databases are migrated in place on start-up (`Database._migrate`). Currency already exists per
executor (`EquityView.currency`) and is shown on the dashboard.

Not yet generic: `Candidate.mint`/`pair`/`liquidity_usd`/`price_native` are DEX vocabulary. For stocks,
`mint` would carry the ticker (e.g. `PTT.BK`) and `pair` the listing; renaming the fields is left for when a
second adapter exists, so this round touches no executor or scanner code.

## Paper first, live only by the owner's decision

* `safety.LIVE_APPROVED_MARKETS = {"meme_solana"}`. `MODE=live` refuses to start for any other market
  (`static_live_problems`). Adding a market there is a code change that requires the owner's written
  approval, the same way the hard ceilings work.
* Each new venue also needs its own live executor and its own hard ceilings in `safety.py` (the current
  ones are in SOL/THB for the Solana wallet). Until then only `PaperExecutor` can run it.
* Broker and exchange keys go only in `.env` on the VPS, as `SecretStr` fields in `Settings`, passed
  through `http.redact` before they reach any log, alert, event or dashboard. They are never added to
  `config.yaml` or to code.

## What this round changed (behaviour unchanged)

* `markets/base.py`: `MarketAdapter`, `EntryGate`, `MarketRegistry`
* `markets/meme_solana.py`: the GeckoTerminal/DexScreener sources, DexScreener price feed and Rug Check
  wiring that used to be inline in `runtime.build_runtime`
* `Orchestrator` takes a generic `gate` (alias `.rug` kept) and an optional `market` for market hours
* `config.yaml: market: meme_solana`; DB columns and migration; live allowlist
* Tests: `tests/test_markets.py` (adapter conformance, trade tagging, closed market, live refusal,
  migration). The existing tests pass unchanged.

## Next rounds (not done)

1. **Central portfolio risk**: caps per asset class and per market (% of equity), a portfolio-wide
   max drawdown stop, and correlation buckets (e.g. all crypto counts as one bucket). This goes in `risk.py`
   and runs before the sizer.
2. **Per-market exit rules**: move SL/TP/trailing/timeout under `markets.<name>.exits` in `config.yaml`,
   with today's top-level values as the meme coin defaults.
3. **Several markets in one process**: `market:` becomes a list; the orchestrator loops over the adapters,
   all sharing one portfolio and one kill switch. This needs multi-currency equity (convert to a base
   currency such as THB or USD), which is the largest piece of work.
4. **Dashboard**: an asset-class column and filter, plus a summary per asset class (builds on the
   dashboard from #6/#8, which already returns `asset_class` on each row through `SELECT *`).
5. **Second adapter**. Suggestion only, for the owner to decide: **major crypto (BTC/ETH spot)** first.
   It trades 24/7 like today, can reuse the USD quote and price-feed style, and has no market-hours or
   settlement rules. Stocks, ETFs and gold need trading hours, a broker API and THB/USD conversion. FX
   needs leverage controls and should come last.

## Round 2: market books (BTC/ETH, gold, ETFs)

The owner chose **BTC/ETH, gold and ETFs** (7 Dec 2026). This round runs them as **paper books** next to the
meme bot. It does not add a live venue.

| Book | Market (`markets/bars.py`) | Symbols | Data | Hours |
|---|---|---|---|---|
| `majors` | `crypto_majors` | BTCUSDT, ETHUSDT | Binance public market data (`data-api.binance.vision`), no key | 24/7 |
| `gold_etf` | `us_etf` | GLD (gold), SPY, QQQ | Yahoo Finance chart endpoint (unofficial), no key | NYSE regular session from Yahoo's `currentTradingPeriod`; no entries **or exits** outside it |

* **Strategy** (`strategies/trend.py`): trend-following on **closed** 1h bars. Entry: fast EMA (20) above slow EMA (50),
  close above the slow EMA, and close at or above the high of the previous 24 bars. Exit: the shared SL / trailing /
  timeout rules, plus the last close falling below the slow EMA. A paper baseline, not an optimised system.
* **Books** (`books.py`): each is a `PaperExecutor` in mode `book:<name>` with its own cash, positions, equity,
  **kill switch**, exits and fees (`config.yaml → books.<name>.rules`, merged like shadows; plumbing keys refused).
  A symbol is not re-entered for 6 h after a close.
* **Isolation:** books run in **their own thread**, so a slow or failing data API cannot delay the meme bot's exits.
  They send no alerts, write no agent events or orders, are ignored by the main cooldowns, and any exception is
  logged and swallowed. **Always paper**: there is no live code path for books, and `LIVE_APPROVED_MARKETS` is unchanged.
* **Dashboard:** "Other markets (paper books)" table (equity, P/L, win %, max DD, open, exits, kill switch).

Still open, for later rounds:
1. **Central portfolio risk** (caps per asset class across books, a portfolio-wide drawdown stop). Today each book
   has its own caps and kill switch, which already bounds each one.
2. **A live venue** for these assets is the owner's decision: an exchange or broker API key (only in `.env`),
   a live executor per venue, and its own hard ceilings in `safety.py`. Options to weigh then: a crypto exchange
   for BTC/ETH, a broker for gold/ETFs, or tokenized versions on Solana through the existing Jupiter executor.

### Update 7 Dec 2026: cbBTC on Solana only

The owner's goal is short-term trading for profit, and the live route would be tokens on Solana through Jupiter.
So the `gold_etf` and Binance `majors` books were removed from `config.yaml` (their DB history stays; the
`us_etf` / `crypto_majors` sources remain in code, unused). One book remains:

* `cbbtc` (`market: solana_majors`, `markets/jupiter_majors.py`): signals from Binance BTCUSDT 1h bars (deep
  reference market), prices from **real Jupiter quotes for cbBTC/USDC**: entries at the USDC->cbBTC quote for the
  actual trade size, marks and exits at the cbBTC->USDC quote for a position-sized amount. Those quotes already
  include pool fees and price impact (measured 7 Dec: about 0.01-0.02 % round trip at $100-$1,000), so the paper
  model only adds the platform fee (0.1 %/side, conservative) and a $0.01 network fee per side.
* WETH was left out: at $50 its quote already showed 0.11 % price impact.

Decided direction for a later live step (owner approval required, nothing built yet): a **separate wallet**
for this book (the meme wallet cap and exit-only logic count the whole wallet), trading **against USDC, not SOL**
(so P/L is BTC only), same codebase and process.
