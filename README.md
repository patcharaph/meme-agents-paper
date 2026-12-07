# meme-agents

A **multi-agent memecoin trading bot** for Solana, built as a portfolio demo. Rule-based agents (Scanner → Rug
Check → Sizer → Executor → Logger) run behind one `Executor` interface. That interface has an honest paper-trading
simulator and a small-budget live executor (Jupiter). The spec lives in **[SPEC.md](SPEC.md)**.

> **Disclaimer.** This is a learning and portfolio demo, **not investment advice**. Memecoin trading is extremely
> risky: scams, rug pulls and **total loss of the money you put in**. Paper results do **not** predict live
> results. Real slippage, liquidity, latency, RPC failures and front-running are only partly modelled. Tools like
> RugCheck reduce some risk but miss plenty. Live mode is only for money you can afford to lose, under a small
> budget (~1,000 THB). You carry all the risk.

## Why

The idea comes from viral "agent terminal" screenshots that show Scanner / Rug Check / Sizer / Executor / Logger
agents next to a dashboard of wins and equity. **Those screenshots' results are not this repo's results, and
numbers like that are not credible.** This project shows the *architecture* and how to report simulated results
honestly: every rejected candidate, every loss, the drawdown and the win rate, all traceable to the trade log.

## Architecture

```mermaid
flowchart LR
  subgraph sources [Pluggable scanners]
    GT[GeckoTerminal]
    DS[DexScreener]
    More[Future sources]
  end
  subgraph agents [Rule-based agents]
    Sc[Scanner]
    Rug[Rug Check]
    Sz[Sizer]
    Ex[Executor interface]
    Lg[Logger]
  end
  GT --> Sc
  DS --> Sc
  More --> Sc
  Sc --> Rug --> Sz --> Ex
  Ex --> Paper[PaperExecutor]
  Ex --> Live[LiveExecutor - Jupiter / Solana]
  Paper --> Lg
  Live --> Lg
  Lg --> Dash[Dashboard]
  Lg --> Sum[reports/daily-summary.json]
  Sum -->|deploy key, this repo only| Gh[GitHub]
  Gh --> Team[Team bots read-only, no VPS access]
  Lg --> Alert[Alerts on stop, crash-loop, kill switch, live fill/exit]
```

| Path | What |
| --- | --- |
| `src/meme_agents/scanner/` | `ScannerSource` protocol, registry, GeckoTerminal + DexScreener adapters, Scanner agent |
| `src/meme_agents/agents/` | Rug Check and Sizer agents |
| `src/meme_agents/markets/` | Market adapters (sources, price feed, entry gate, hours); `meme_solana` is the first. See [docs/multi-asset-design.md](docs/multi-asset-design.md) |
| `src/meme_agents/executors/` | `Executor` interface, `PaperExecutor`, `LiveExecutor`, Jupiter + RPC clients |
| `src/meme_agents/orchestrator.py` | Fixed-order pipeline: scan/open and mark/exit loops |
| `src/meme_agents/risk.py` | SL / TP / trailing stop / timeout, daily kill switch |
| `src/meme_agents/safety.py` | Live start gate (`LIVE_CONFIRM`, caps, wallet balance check) |
| `src/meme_agents/trade_logger.py`, `db.py` | Logger agent and SQLite storage |
| `src/meme_agents/reasons.py` | `ReasonWriter`: mock by default, optional OpenRouter paraphrase |
| `src/meme_agents/reports.py`, `alerts.py` | `daily-summary.json`, alert channels |
| `src/meme_agents/app.py`, `web/` | FastAPI `/health`, `/api/state`, dashboard |
| `config.yaml` | All risk rules and knobs (committed, no secrets) |

## Run locally

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/) (`uv.lock` pins every dependency).

```bash
uv sync                                  # install from the lock file
uv run pytest                            # full suite, no network, no API keys needed
uv run python -m meme_agents serve       # MODE=paper by default; creates data/meme_agents.db on first run
# open http://127.0.0.1:8000  (dashboard)   http://127.0.0.1:8000/health
```

Paper mode needs no wallet and no keys. The SQLite database is created automatically. Other commands:

```bash
uv run python -m meme_agents write-summary       # write reports/daily-summary.json now
uv run python -m meme_agents reset-kill-switch   # owner only: re-arm after a kill switch
uv run python -m meme_agents check-live          # run the live start gate without trading
```

## Run on the VPS (Docker Compose)

Pae rents and controls the VPS. 1 vCPU and 1 GB RAM are enough; pick any provider. Team bots get no SSH or
shell access to it. There is **one install path: `/opt/meme-agents-paper`**, run by a **non-root user**
(`meme` below) who owns the checkout, the deploy key and the cron jobs.

**As root, once:**

```bash
timedatectl set-timezone Asia/Bangkok
apt update && apt -y upgrade
fallocate -l 1G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile
echo '/swapfile none swap sw 0 0' >> /etc/fstab
curl -fsSL https://get.docker.com | sh                 # Docker + compose plugin
ufw allow OpenSSH && ufw --force enable                 # dashboard stays on 127.0.0.1; no other port needed

adduser --disabled-password --gecos "" meme
usermod -aG docker meme                                 # cron jobs call `docker compose`
git clone https://github.com/patcharaph/meme-agents-paper.git /opt/meme-agents-paper
chown -R meme:meme /opt/meme-agents-paper
cd /opt/meme-agents-paper && mkdir -p data reports && chown -R 10001:10001 data reports
```

The container runs as uid 10001, so `data/` and `reports/` must belong to `10001:10001`. If the logs show
`sqlite3.OperationalError: unable to open database file`, `data/` is not writable by uid 10001. Fix it with
`sudo chown -R 10001:10001 data reports` from `/opt/meme-agents-paper`, then `docker compose up -d`.

The `docker` group is root-equivalent on this machine. Only Pae's own user belongs in it; never a team bot.

**As `meme` (`su - meme`):**

```bash
cd /opt/meme-agents-paper
cp .env.example .env && chmod 600 .env && nano .env     # MODE=paper + alert channel(s); never commit or paste it
docker compose up -d --build
docker compose ps                                       # should show (healthy) after ~30 s
curl -s 127.0.0.1:8000/health
docker compose logs -f --tail=200 bot                   # rotated at 10 MB x 5 files
```

- **Dashboard** (bound to localhost): from your laptop, `ssh -L 8000:127.0.0.1:8000 meme@<vps-ip>` (or `root@`),
  then open http://127.0.0.1:8000. Read-only: portfolio value and P/L (quote currency, % and approx. THB at
  `live.thb_per_usd`), trade stats, equity curve, daily P/L, open positions with SL/TP/trailing levels,
  filterable/sortable trade history with entry/exit reasons, and agent status. Light/dark, phone-friendly,
  auto-refresh.
- **Update the code:** `sudo -u meme bash /opt/meme-agents-paper/scripts/deploy.sh`. It backs up the DB,
  fast-forwards to `origin/main` (stops on local changes), rebuilds, and waits until the container is healthy.
  If it is not healthy, the script prints the rollback command. It never touches `.env`.
- **Backups:** `scripts/backup_db.sh [label]` writes a consistent, gzipped SQLite copy to `~/backups`,
  keeping 14 days (`KEEP_DAYS`). Restore: stop the bot, `gunzip` the copy over `data/meme_agents.db`
  (owned 10001:10001), then start the bot.

**Cron** (as `meme`: `crontab -e`). Logs and state go under `$HOME`, so no root is needed:

```
55 23 * * * REPORT_REMOTE=git@github.com:patcharaph/meme-agents-paper.git bash /opt/meme-agents-paper/scripts/push_daily_summary.sh >> $HOME/meme-agents-push.log 2>&1
*/5 * * * * bash /opt/meme-agents-paper/scripts/watchdog.sh >> $HOME/meme-agents-watchdog.log 2>&1
15 4 * * * bash /opt/meme-agents-paper/scripts/backup_db.sh >> $HOME/meme-agents-backup.log 2>&1
0 8 * * * cd /opt/meme-agents-paper && docker compose exec -T bot python -m meme_agents review --send >> $HOME/meme-agents-review.log 2>&1
```

**Daily Claude review** (the `review` line above): every morning Claude Opus 5.5 (through OpenRouter,
`anthropic/claude-opus-5.5`) reads yesterday's
trades and writes `reports/review-<date>.md` in Thai, then emails it. It is a report only: it never changes
`config.yaml` or places or closes orders, and no agent reads it. Only trade data is sent (no `.env` values, keys,
wallet address or RPC URL); it passes through OpenRouter. Needs `OPENROUTER_API_KEY` in `.env` (about 10k
input tokens a day).
`python -m meme_agents review --dry-run` prints exactly what would be sent, without calling the API.

### Deploy key: separate from the wallet key

The VPS pushes `reports/daily-summary.json` to the **`reports` branch** with an SSH **deploy key that can write to
this repo only**. Team bots read it at `reports/daily-summary.json` on that branch.

```bash
# as meme
ssh-keygen -t ed25519 -f ~/.ssh/meme_agents_deploy -N "" -C "meme-agents VPS deploy key"
cat ~/.ssh/meme_agents_deploy.pub
# GitHub → this repo → Settings → Deploy keys → Add deploy key → paste → tick "Allow write access"
REPORT_REMOTE=git@github.com:patcharaph/meme-agents-paper.git bash /opt/meme-agents-paper/scripts/push_daily_summary.sh
```

- It is a repo-scoped deploy key, not an account or organisation key.
- It lives in `/home/meme/.ssh/`. The **wallet key** lives only in `.env` (`WALLET_PRIVATE_KEY`). Never reuse one
  for the other. The deploy key never signs transactions.
- `scripts/push_daily_summary.sh` refreshes the file and refuses to push anything secret-shaped (key blocks,
  `api-key`, RPC provider names, base58 strings of 64+ characters). It then copies `reports/` into a **separate
  clone** (`$HOME/meme-agents-reports`) and pushes the `reports` branch. It never pulls into
  `/opt/meme-agents-paper`, so the running code only changes when you deploy it yourself.

**Stop the deploy key from writing `main`.** Write access on a deploy key covers every branch, so add a ruleset:
GitHub → repo → Settings → Rules → Rulesets → **New branch ruleset**:

- Name `protect-main`, Enforcement **Active**, Target branches **Include default branch**.
- Rules: **Restrict deletions**, **Block force pushes**, **Require a pull request before merging**.
- Bypass list: leave **Deploy keys** out. Add only *Repository admin* if you need an emergency bypass.

A deploy key cannot open a pull request, so it can then push only to `reports`. Check it from the VPS:
`git -C $HOME/meme-agents-reports push origin HEAD:main` must be rejected by the ruleset.

### Turning on live mode safely

1. Run paper on the VPS for **1–2 days** first (dry run). If it cannot start, the kill switch misbehaves, or the
   logs look wrong, fix that before going live.
2. Create a **brand-new wallet** used for nothing else. Fund it by hand with about 1,000 THB of SOL. Never connect
   it to a bank account or main wallet, and never automate top-ups.
3. In `.env` on the VPS: `MODE=live`, `LIVE_CONFIRM=yes`, `WALLET_PRIVATE_KEY=…`, `SOLANA_RPC_URL=…` (a paid
   RPC such as Helius or QuickNode is recommended; prices vary, any provider works), optionally `JUPITER_API_KEY`.
4. Check `config.yaml → live:` (`max_wallet_thb`, `thb_per_usd` = today's rate within 25–60,
   `max_position_pct` 10–20, `min_lp_locked_pct`). The code refuses values above its hard ceilings: 1,000 THB
   or 1.0 SOL wallet, 20% per trade, 3 open positions, 5% entry and 25% exit slippage, 20% daily kill switch.
5. `docker compose run --rm bot python -m meme_agents check-live`, then `docker compose up -d`.
6. If the gate fails, the process exits with code 2 and lists every problem. Docker keeps retrying with backoff
   until you fix `.env` or set `MODE=paper`.

Every live fill, exit and failure sends an alert. To stop live trading, set `MODE=paper` (or remove
`LIVE_CONFIRM`) and run `docker compose up -d`.

What the bot does on its own in live mode, so the alerts make sense:

- **Pending trades.** If a swap was sent but the RPC cannot tell whether it landed, the bot never sends a second
  one. It records a *pending* position with the signature, re-checks it every tick against the chain and the
  wallet, and alerts once when it resolves.
- **Exit failures.** A refused or failed exit alerts at most every 10 minutes per position; the 5th failure in a
  row sends an `exit_failed_critical` alert. That usually means the pool has drained: check it by hand.
- **Exit-only mode.** If the wallet is over its cap at restart while positions are still open, the bot starts
  anyway but only manages exits, and alerts `exit_only`. Withdraw the excess by hand.
- **Total-loss stop.** Besides the −20% daily kill switch, a −50% cumulative stop halts trading.
- **Rent reclaim.** After a full sell, the emptied token account is closed on a later tick and its ~0.002 SOL
  rent comes back to the wallet; the trade's P/L is credited (`rent_refund` event). If it cannot close after 3
  tries it logs `rent_refund_failed` and the rent can be reclaimed by hand.
- **Priority fees.** Jupiter picks the fee, capped at `live.max_priority_fee_lamports_entry` / `_exit`;
  an order quoting more is not signed.

## Data sources

Checked on 6 Dec 2026. Free tiers only; no paid key is required.

| Source | Used for | Limits (as documented) |
| --- | --- | --- |
| [GeckoTerminal API](https://api.geckoterminal.com/docs/index.html) | `new_pools`, `trending_pools` discovery | API docs say ~10 req/min, [CoinGecko support](https://support.coingecko.com/articles/6867086195-does-geckoterminal-have-an-api) says 30/min. **Conflicting**, so the client uses 10/min. Data cached ~1 min, API in beta. |
| [DexScreener API](https://docs.dexscreener.com/api/reference) | Prices/liquidity/volume of known tokens, optional search scanner | ~300/min for pair/token endpoints, ~60/min for profiles/boosts. No public "new pairs" feed. |
| [RugCheck API](https://api.rugcheck.xyz/swagger/index.html) | Per-token risk report (Solana) | [FluxRPC docs](https://fluxrpc.com/docs/rugcheck/getting-started) say 1 req/s keyless, [pricing page](https://rugcheck.xyz/api) says 3/s. **Conflicting**, so the client uses 1/s. Free reports are cached; `refresh`/bulk are paid. |
| [Jupiter Swap API v2](https://developers.jup.ag/docs/swap) | Live swaps (`/order` → sign → `/execute`) | Keyless 0.5 req/s; free key 1 req/s; `/execute` has its own bucket. |
| [Binance market data](https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints) (`data-api.binance.vision`) | `majors` paper book: BTC/ETH 1h bars and prices | Public, no key. A few calls per minute. |
| [Jupiter quote API](https://dev.jup.ag/docs/swap) (`lite-api.jup.ag/swap/v1/quote`) | `cbbtc` paper book: cbBTC/USDC buy and sell prices for the real trade size | Keyless; the book asks about 2 quotes a minute while holding. |

The client retries with backoff on 429/5xx (honouring `Retry-After` / `x-ratelimit-reset`) and caches GETs for
30 s. If a source is down, the round is logged and skipped: no data means no trade.

**Other markets (paper books):** `config.yaml → books:` runs cbBTC on Solana (`cbbtc`) as a separate paper
portfolio with a trend strategy on 1h bars (signals from Binance BTCUSDT, prices from Jupiter quotes), in its own
thread. It is always paper. See
[docs/multi-asset-design.md](docs/multi-asset-design.md#round-2-market-books-btceth-gold-etfs).

## Design decisions

- **Why one `Executor` interface?** Paper and live share every agent, rule and log line, so paper results test the
  same code path that trades live. Swapping executors is one env var plus the safety gate.
- **Why rule-based agents?** They are testable, cheap (near zero), and explainable. An LLM picking trades would be
  non-reproducible and easy to fool. The LLM only rephrases logged facts.
- **Why a fee/slippage model?** Paper fills at the mid price flatter every strategy. Thin memecoin pools move a lot
  on small orders, so the model charges for size relative to liquidity and refuses fills above a slippage cap.
- **Why a kill switch, even in paper?** Same code in both modes, and it is tested before real money depends on it.
  It persists across restarts so a crash-loop cannot re-arm trading.

## Results

Every number here must match the trade log in SQLite and `reports/daily-summary.json`, losses included.

[TODO: results after dry run and live]

<!-- Template once runs finish:
| Run | Dates | Start → end equity | PnL | Trades | Win rate | Max drawdown | Common errors | Lessons |
-->

## Secret hygiene

- `.env` is gitignored; `.env.example` holds names only. `tests/test_repo_hygiene.py` fails if `.env` is
  committable, if `.env.example` has values, or if key-shaped strings (private key blocks, 64-byte keypair arrays,
  base58 secret keys, `sk-…` keys, GitHub tokens, webhook URLs) appear in committable files.
- Also scan with [gitleaks](https://github.com/gitleaks/gitleaks) before pushing:
  `gitleaks detect --source . --redact` (history) and `gitleaks protect --staged` (pre-commit).
- `daily-summary.json` has a key whitelist; writing any other key raises.

## สรุปภาษาไทย

เดโมบอทเทรดเหรียญ meme แบบหลายเอเจนต์บน Solana: Scanner → Rug Check → Sizer → Executor → Logger. ทุกเอเจนต์ทำงานตามกฎ ส่วน LLM ใช้แค่เขียนเหตุผล.
ค่าเริ่มต้นเป็น `MODE=paper` (fill จำลองที่คิดค่าธรรมเนียมและ slippage มีเพดาน slippage 2% และมี SL / TP / trailing stop).
โหมด live สวอปผ่าน Jupiter สตาร์ทได้เฉพาะเมื่อตั้ง `LIVE_CONFIRM=yes` และผ่านเกณฑ์ทั้งหมด: วอลเล็ตไม่เกิน 1,000 บาท, เพดานต่อไม้ไม่เกิน 20%, มี `MAX_OPEN_POSITIONS`, kill switch −20% และไม่มีการเติมเงินอัตโนมัติ.
คีย์วอลเล็ตอยู่ที่ `.env` บน VPS เท่านั้น. Deploy key ใช้ push `reports/daily-summary.json` ไปที่ branch `reports` และเป็นคนละอันกับคีย์วอลเล็ต.
บอทในทีมอ่านไฟล์นี้จาก GitHub ได้อย่างเดียว. ผลจริงจะใส่หลัง dry run และ live โดยไม่แต่งตัวเลข. เหรียญ meme เสี่ยงขาดทุนทั้งจำนวน
