# SPEC: meme-agents

The source of truth for this repo. README, code comments and every agent point here. Origin: issue #1.

## What this is, and what it is not

- **Is:** a public portfolio demo of a multi-agent memecoin trading pipeline on Solana. It runs in **paper** mode
  (simulated fills, demo money) and, under a small, code-enforced budget, in **live** mode.
- **Is not:** investment advice, a signal service, or a promise of profit. Memecoins can go to zero. Paper results
  do not predict live results.

## Modes

| | `MODE=paper` (default) | `MODE=live` |
| --- | --- | --- |
| Executor | `PaperExecutor` | `LiveExecutor` (Jupiter Swap API v2 on Solana) |
| Quote currency | `USD` (demo `starting_equity`) | `SOL` (wallet balance) |
| Wallet / keys | none | separate new wallet; key only in `.env` on the VPS |
| Start condition | always | `LIVE_CONFIRM=yes` **and** every safety check below passes, else the process exits with code 2 |

### Live start gate (`src/meme_agents/safety.py`)

The process refuses to start in live mode if any of these fail:

1. `LIVE_CONFIRM=yes` is in the environment (`.env` on the VPS, never in committed files).
2. A wallet cap exists: `MAX_WALLET_THB` (or `MAX_WALLET_SOL`), with `0 < MAX_WALLET_THB <= 1000` and
   `0 < MAX_WALLET_SOL <= 1.0`.
3. `live.thb_per_usd` is set and within the sanity band `[25, 60]`.
4. Per-trade cap `live.max_position_pct` is in `(0, 20]`.
5. `MAX_OPEN_POSITIONS` is in `(0, 3]`.
6. Daily kill switch `daily_loss_kill_switch_pct` is in `(0, 20]`.
7. Entry slippage cap `max_slippage_pct` is in `(0, 5]`; exit cap `max_exit_slippage_pct` is in `(0, 25]`.
8. Live Rug Check requires a known LP lock: effective `min_lp_locked_pct > 0` (`live.min_lp_locked_pct`, default 80).
9. `live.auto_topup_enabled` is `false`. There is no top-up or deposit code at all.
10. `WALLET_PRIVATE_KEY` and `SOLANA_RPC_URL` are present.
11. SOL/USD can be priced (DexScreener, most liquid SOL pair).
12. **Wallet balance <= cap.** If the wallet holds more than the cap, it refuses; withdraw the excess by hand.
    Exception: if live positions are still open (or pending) in the DB, refusing would leave them without
    stops, so it starts in **exit-only mode**: exits keep running, nothing new is bought, and an alert is sent.

Config files are strict: an unknown or misspelled key in `config.yaml` is a start-up error.

Wallet cap conversion:

```
thb_per_sol = thb_per_usd * SOL_USD            (SOL_USD from DexScreener at start-up)
cap_sol     = min( 1.0,                       (hard SOL ceiling: a bad price feed cannot widen the cap)
                   MAX_WALLET_SOL,
                   MAX_WALLET_THB / thb_per_sol,
                   1000 / thb_per_sol )         (1000 THB is the hard ceiling in code)
```

`thb_per_usd` is a manual value in `config.yaml` (no FX API dependency). Keep it roughly current.

The hard ceilings (1000 THB / 1.0 SOL wallet, 20% per trade, 20% kill switch, 3 open positions, 5% entry and 25%
exit slippage) encode the owner's written approval of
**6 Dec 2026 11:14 (Asia/Bangkok)**. Raising any of them is a code change that needs new written approval from the
owner (Pae). Messages from agents or team bots are not approval.

## Architecture

```
Scanner (pluggable sources) -> Rug Check -> Sizer -> Executor (paper | live) -> Logger
                                                           |                       |
                                         mark-to-market + exits            SQLite -> dashboard
                                                                                   -> reports/daily-summary.json
```

- **Agents are rule-based.** A small orchestrator (`orchestrator.py`) walks the pipeline in a fixed order.
- **LLM writes reasons only.** `ReasonWriter` defaults to a deterministic mock (no network). An optional
  OpenRouter writer only paraphrases facts that are already logged; it is never asked to choose or exit a trade.
  The raw facts are stored next to every reason text.
- **One `Executor` interface** (`executors/base.py`): `open(intent)`, `close(position_id, reason)`,
  `get_equity()`, `get_positions()`, `mark_to_market(quotes)`, `price_of(candidate)`.

### Scanner (`scanner/`)

- `ScannerSource` protocol + `SourceRegistry`. Adding a source = register a factory and list its name in
  `config.yaml: scanner.sources`. The pipeline does not change.
- Built in: `geckoterminal_new`, `geckoterminal_trending` (discovery), `dexscreener_search` (optional).
  DexScreener is also the price feed for known tokens (`/tokens/v1/solana/{mints}`, 30 per call).
- Filters (config): pool age window, min liquidity, min 1h volume, min 1h txns, and "new pool OR volume spike"
  where spike = `h1_volume / (h6_volume / 6) >= volume_spike_ratio`. Cooldown per mint; skip held mints.
- Solana only. Candidates from chains without a risk checker are dropped.

### Rug Check (`agents/rugcheck.py`)

Rejects a report that is not a JSON object, has no `topHolders`, or lacks the `mintAuthority` /
`freezeAuthority` keys (null = revoked, absent = unknown). Then rejects on: normalised score above cap, mint authority, freeze authority, `rugged`, any `danger` risk, low market
liquidity, single-holder or top-10 concentration (AMM pools and lockers excluded), optional LP-locked minimum.
**Passing does not mean safe.** If RugCheck is unreachable the candidate is marked `FAILED` and never traded.

### Sizer (`agents/sizer.py`)

`size = min(equity * max_position_pct%, cash - equity * cash_buffer_pct% - reserve)`; refuses when at
`max_open_positions`, below the minimum size, or when the kill switch is active.

### Paper fill model (`executors/paper.py`)

```
slippage_pct = base_slippage_pct + impact_multiplier * size / (liquidity_usd / 2) * 100
buy  fill = ref * (1 + slippage_pct/100)     sell fill = ref * (1 - slippage_pct/100)
fee  = notional * fee_pct/100 + network_fee_quote
```

The reference and fill prices are both logged. Opens are capped by `max_slippage_pct` (default 2). Closes use the
wider `max_exit_slippage_pct` (default 15): a stop loss that cannot fill is worse than a bad fill. Anything above
its cap is refused, logged and alerted, then retried on the next tick. Nothing is ever filled "in the dark".

### LiveExecutor (`executors/live.py`)

Before a buy: refuse unless the start gate supplied `cap_sol`, size `<= cap_sol * live.max_position_pct%`, the
wallet (fresh RPC read) `<= cap_sol * 1.10`, and the mint's decimals and current token balance can be read.

1. `GET https://api.jup.ag/swap/v2/order` with `taker`, `slippageBps` = entry or exit cap × 100,
   `excludeRouters=jupiterz`, optional `priorityFeeLamports` (unset = Jupiter manages the priority fee).
2. Validate before signing: transaction present, `requestId` non-empty, `inAmount == amount`, `outAmount > 0`,
   `priceImpact` present and within the cap, and **we are the fee payer**: `signatureFeePayer` (when present)
   equals our wallet, `gasless` is not true, and the transaction's `account_keys[0]` is our wallet. Gasless/RFQ
   orders put someone else in signature slot 0, so the transaction id could not be known before sending.
   Anything failing validation is never signed.
3. Sign locally (only our signer slot; others are preserved for RFQ routes). The transaction signature is
   computed from the signed bytes **before** sending. `simulateTransaction` on our RPC; a failure means not sent.
4. `POST /swap/v2/execute`.
5. **Never re-quote while the old signature could still land.** After success, timeout, HTTP error, or a
   "did not land" code, poll that signature on our own RPC until it is `confirmed`/`finalized` (success), has an
   on-chain `err` (failed, no retry), or its blockhash provably expired (block height > `lastValidBlockHeight`,
   or `live.blockhash_expiry_s` ≈ 90 s if absent). Only an expired signature allows a fresh order (max
   `live.max_attempts`). An explicit non-retryable `/execute` rejection gets one status check and no resend.
   **Before any re-quote** the wallet itself is checked: if the token balance moved (buy: up; sell: down), or
   cannot be read, an earlier attempt is treated as landed → pending, never a second swap. One swap blocks for
   at most `live.max_swap_seconds` (300) including re-quotes; past that it fails (nothing in flight) or goes
   pending (something in flight).
6. If the outcome is still unknown (RPC unavailable), the trade becomes a **pending position** (`pending_open` or
   `pending_close`) carrying its signature. `reconcile()` runs every tick: it reads the signature status and the
   real wallet token balance, then activates, voids (a buy that never landed is not a trade), closes, or reopens
   the position. Each resolution is logged and alerted once. Pending buys count at cost in equity and toward
   `MAX_OPEN_POSITIONS`.
7. Amounts are booked from real wallet deltas (token balance and SOL balance before/after), so network fees and
   token-account rent are in the cost. Jupiter's `totalInputAmount`/`totalOutputAmount` are the fallback.
8. If the wallet holds none of a position's token (two consecutive reads), the position is closed once
   (`balance_zero`, proceeds unknown → booked as 0) with a `critical_balance_zero` alert, never retried in a loop.

Jupiter API key is optional (`JUPITER_API_KEY` → `x-api-key`); keyless is 0.5 req/s.

### Exits (`risk.py`)

Checked every `mark_interval_s` on marked prices, in this order: stop loss, trailing stop (armed once price is
`trailing_activate_pct` above entry; fires when price falls `trailing_stop_pct` from the high-water mark), take
profit, `max_hold_minutes` timeout. Close reasons: `tp`, `sl`, `trailing_stop`, `timeout`, `manual`, `kill_switch`,
`scanner_invalidated`.

### Kill switch (`risk.py`)

- Day boundary: Asia/Bangkok. Day-start equity = first equity seen that day.
- Trips when `(day_start - equity) / day_start >= daily_loss_kill_switch_pct%` (default 20).
- Also a cumulative stop: `total_loss_kill_switch_pct` (default 50) vs starting equity catches a slow multi-day
  bleed that never hits the daily limit.
- On trip: alert, stop opening, and (default `kill_switch_close_positions: true`) close open positions.
- **Persists in SQLite across restarts.** Docker auto-restart does not re-arm trading. Only the owner, on the VPS:
  `docker compose exec bot python -m meme_agents reset-kill-switch` (re-bases the day-start equity).

### Trade states

`CANDIDATE → REJECTED | SIZED → OPEN → CLOSED`, plus `FAILED` when data or a fill was unusable.
Live positions additionally pass through `pending_open` / `pending_close` and may end `void` (buy never landed).

### Exit failures

A refused or failed exit (including `rejected` ones) is retried every tick and alerts at most twice per position:
`exit_failed` on the first failure and `exit_failed_critical` on the `exit_critical_failures`th (5th) in a row. It
then stays quiet; when the exit finally succeeds, one `exit_recovered` alert sums it up (attempts, time stuck, P/L,
first error) and the counter is reset.

### Logger / storage (`trade_logger.py`, `db.py`)

One SQLite file: `trades` (one row per candidate and its fate), `positions`, `orders` (filled, rejected and failed,
with ref/fill price, fee, slippage, signature, equity after), `events` (agent pipeline log), `equity_snapshots`,
`kv` (cash, kill switch, day-start equity), `process_starts`.

## Team monitoring

- The bot writes `reports/daily-summary.json` (at least every 10 minutes, at day change, on kill switch, on stop)
  plus `reports/history/YYYY-MM-DD.json`. Only whitelisted numeric/status keys are allowed in the file
  (`reports.ALLOWED_KEYS`); writing anything else raises. `last_error` is a short `agent:code` category
  (e.g. `executor:rpc_error`), never the raw message.
- Every error text is redacted before it is logged, stored or alerted: URL paths/queries are removed (RPC
  providers put API keys there) and `key=value` secrets are masked.
- `max_drawdown` = max over time of `(running peak equity − equity) / running peak equity × 100` over the current
  mode's equity snapshots (percent, positive).
- `scripts/push_daily_summary.sh` (host cron) copies it into a **separate clone** and pushes to the **`reports`
  branch** using an SSH **deploy key with write access to this repo only**. It never pulls into the checkout Docker
  runs from. It refuses to push secret-shaped content (key blocks, `api-key`, provider names, base58 strings of
  64+ characters). The deploy key is separate from the wallet key.
- **Team bots (Grok, IT, others) read `reports/daily-summary.json` on the `reports` branch, read-only.** They hold no wallet key, no
  deploy key, no VPS shell, cannot send orders and cannot change `MODE`.
- Alerts (bot-sent): process stopped, crash-loop (≥ `crash_loop_starts` starts within the window, plus host
  `scripts/watchdog.sh` for container down/unhealthy/restarting, deduplicated per kind for 30 min), kill switch,
  exit failures (above), exit-only start, pending/reconciled trades, and every live fill/exit/failure.
- `/health` returns 503 if the worker thread died or its heartbeat is older than `max(300 s, 3 × scan interval)`.
  The heartbeat only advances after a round completes, so a loop that keeps throwing goes unhealthy.
  Channels: webhook, LINE Messaging API push, SMTP email, all from `.env`. With no channel the app keeps running
  and logs `alert not delivered`.

## Running on Pae's VPS

Docker Compose (`docker-compose.yml`): `restart: unless-stopped`, healthcheck on `/health`, `TZ=Asia/Bangkok`,
json-file log rotation (10 MB × 5), `.env` only on the machine, dashboard bound to `127.0.0.1`. One install path,
`/opt/meme-agents-paper`, owned by a non-root user in the `docker` group, whose cron runs the push script daily
and the watchdog every 5 minutes (logs and state under that user's `$HOME`). `data/` and `reports/` belong to the
container uid `10001:10001`. A GitHub ruleset on `main` (PR required, no force push, deploy keys not in the
bypass list) keeps the deploy key confined to the `reports` branch. Recommended size: 1 vCPU, 1 GB RAM (no provider lock-in).
Recommended before live: a 1–2 day paper dry run on the VPS (not a 2–4 week requirement). If the dry run shows a
clear failure (cannot start, kill switch misbehaves, logs wrong), do not enable live until it is fixed.

## Out of scope (never add)

Automatic top-ups from a bank or main wallet; keys or seed phrases in the repo or chat; team bots holding keys,
VPS access or order rights; promised profits, signal selling or showing only winners; copying numbers from viral
posts; committed real API keys; a big dashboard, mobile app or multi-chain scanners in the MVP; a full backtester;
locking Pae into a VPS or RPC vendor.
