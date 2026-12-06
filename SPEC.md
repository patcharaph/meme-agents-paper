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
2. A wallet cap exists: `MAX_WALLET_THB` (or `MAX_WALLET_SOL`), with `0 < MAX_WALLET_THB <= 1000`.
3. `live.thb_per_usd` is set, so the THB cap can be converted to SOL.
4. Per-trade cap `live.max_position_pct` is in `(0, 20]`.
5. `MAX_OPEN_POSITIONS` is set and `> 0`.
6. Daily kill switch `daily_loss_kill_switch_pct` is in `(0, 20]`.
7. `live.auto_topup_enabled` is `false`. There is no top-up or deposit code at all.
8. `WALLET_PRIVATE_KEY` and `SOLANA_RPC_URL` are present.
9. SOL/USD can be priced (DexScreener, most liquid SOL pair).
10. **Wallet balance <= cap.** If the wallet holds more than the cap, it refuses; withdraw the excess by hand.

Wallet cap conversion:

```
thb_per_sol = thb_per_usd * SOL_USD            (SOL_USD from DexScreener at start-up)
cap_sol     = min( MAX_WALLET_SOL,
                   MAX_WALLET_THB / thb_per_sol,
                   1000 / thb_per_sol )         (1000 THB is the hard ceiling in code)
```

`thb_per_usd` is a manual value in `config.yaml` (no FX API dependency). Keep it roughly current.

The hard ceilings (1000 THB, 20% per trade, 20% kill switch) encode the owner's written approval of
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

Rejects on: normalised score above cap, mint authority, freeze authority, `rugged`, any `danger` risk, low market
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

The reference and fill prices are both logged. If estimated slippage exceeds `max_slippage_pct` (default 2), the
open **or close** is refused and logged; it is retried on the next tick. Nothing is ever filled "in the dark".

### LiveExecutor (`executors/live.py`)

1. `GET https://api.jup.ag/swap/v2/order` with `taker`, `slippageBps = max_slippage_pct * 100`, optional
   `priorityFeeLamports` (unset = Jupiter manages the priority fee).
2. Refuse to sign if the quote's `priceImpact` exceeds `max_slippage_pct` or is missing.
3. Sign locally (only our signer slot; others are preserved for RFQ routes), `POST /swap/v2/execute`.
4. Confirm on **our own** RPC (`getSignatureStatuses`, `confirmed`/`finalized`, no `err`) before recording a fill.
5. Retry with a fresh order (max `live.max_attempts`) only when Jupiter says the transaction did not land or
   expired (codes -1, -1000, -1004, -1005, -2000, -2003). An unconfirmed signature is never resent; it is logged
   with its signature and alerted for manual review.
6. Signatures, statuses and errors go to the `orders` table. Every live fill and exit triggers an alert.

Jupiter API key is optional (`JUPITER_API_KEY` → `x-api-key`); keyless is 0.5 req/s.

### Exits (`risk.py`)

Checked every `mark_interval_s` on marked prices, in this order: stop loss, trailing stop (armed once price is
`trailing_activate_pct` above entry; fires when price falls `trailing_stop_pct` from the high-water mark), take
profit, `max_hold_minutes` timeout. Close reasons: `tp`, `sl`, `trailing_stop`, `timeout`, `manual`, `kill_switch`,
`scanner_invalidated`.

### Kill switch (`risk.py`)

- Day boundary: Asia/Bangkok. Day-start equity = first equity seen that day.
- Trips when `(day_start - equity) / day_start >= daily_loss_kill_switch_pct%` (default 20).
- On trip: alert, stop opening, and (default `kill_switch_close_positions: true`) close open positions.
- **Persists in SQLite across restarts.** Docker auto-restart does not re-arm trading. Only the owner, on the VPS:
  `docker compose exec bot python -m meme_agents reset-kill-switch` (re-bases the day-start equity).

### Trade states

`CANDIDATE → REJECTED | SIZED → OPEN → CLOSED`, plus `FAILED` when data or a fill was unusable.

### Logger / storage (`trade_logger.py`, `db.py`)

One SQLite file: `trades` (one row per candidate and its fate), `positions`, `orders` (filled, rejected and failed,
with ref/fill price, fee, slippage, signature, equity after), `events` (agent pipeline log), `equity_snapshots`,
`kv` (cash, kill switch, day-start equity), `process_starts`.

## Team monitoring

- The bot writes `reports/daily-summary.json` (at least every 10 minutes, at day change, on kill switch, on stop)
  plus `reports/history/YYYY-MM-DD.json`. Only whitelisted numeric/status keys are allowed in the file
  (`reports.ALLOWED_KEYS`); writing anything else raises.
- `max_drawdown` = max over time of `(running peak equity − equity) / running peak equity × 100` over the current
  mode's equity snapshots (percent, positive).
- `scripts/push_daily_summary.sh` (host cron) commits and pushes it using an SSH **deploy key with write access to
  this repo only**. The deploy key is separate from the wallet key.
- **Team bots (Grok, IT, others) read `daily-summary.json` from GitHub, read-only.** They hold no wallet key, no
  deploy key, no VPS shell, cannot send orders and cannot change `MODE`.
- Alerts (bot-sent): process stopped, crash-loop (≥ `crash_loop_starts` starts within the window, plus host
  `scripts/watchdog.sh` for container down/unhealthy/restarting), kill switch, and every live fill/exit/failure.
  Channels: webhook, LINE Messaging API push, SMTP email, all from `.env`. With no channel the app keeps running
  and logs `alert not delivered`.

## Running on Pae's VPS

Docker Compose (`docker-compose.yml`): `restart: unless-stopped`, healthcheck on `/health`, `TZ=Asia/Bangkok`,
json-file log rotation (10 MB × 5), `.env` only on the machine, dashboard bound to `127.0.0.1`. Host cron runs the
push script daily and the watchdog every 5 minutes. Recommended size: 1 vCPU, 1 GB RAM (no provider lock-in).
Recommended before live: a 1–2 day paper dry run on the VPS (not a 2–4 week requirement). If the dry run shows a
clear failure (cannot start, kill switch misbehaves, logs wrong), do not enable live until it is fixed.

## Out of scope (never add)

Automatic top-ups from a bank or main wallet; keys or seed phrases in the repo or chat; team bots holding keys,
VPS access or order rights; promised profits, signal selling or showing only winners; copying numbers from viral
posts; committed real API keys; a big dashboard, mobile app or multi-chain scanners in the MVP; a full backtester;
locking Pae into a VPS or RPC vendor.
