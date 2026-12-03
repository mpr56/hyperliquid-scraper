# Hyperliquid copy bot — design

Date: 2026-12-03 · Owner: Manav · Source sketch: "Hyperliquid copy bot: design sketch" (Dec 3, 2026)

## Intent

Manav wants to follow Navier, a large Hyperliquid trader, with a small account ($200–$1,000) without watching
the screen. A single Python service watches Navier's wallet and mirrors the *moves Navier makes from now on*, scaled
to Manav's equity, on Manav's own account. It trades through an agent wallet that can't withdraw, enforces Manav's
own risk limits, and proves itself in paper mode before real money goes in. Later it should take a second leader
(ferall) and feed a bigger wallet tracker.

**Why moves-from-now-on (decided by Manav):** a position Navier already holds may be near his exit. Copying it at
today's price means buying in at an unknown point in his trade. The bot only enters when Navier enters or adds,
so every entry is at a moment and price he chose.

## Leader

- Navier: `0xd9012a0c82242b04ee09e45e98b24903f982d975`, allocation 1.0.

## Goals

- Mirror Navier's opens, adds, trims, closes and flips from the moment the bot starts, sized by share of equity.
- Never hold a position after Navier has exited that coin, even after downtime.
- Be correct after missed WebSocket events or a restart (no doubled or stale positions).
- Paper mode that runs against Navier's real live trades and reports paper PnL after fees vs Navier's PnL.
- Every copy, skip and error logged in SQLite and sent to Telegram.
- Live mode via an agent wallet, behind a config switch that defaults to `paper`.

## Non-goals (for this build)

- Copying Navier's take-profit / stop orders (we copy position changes plus our own stop).
- Finding ferall's wallet (sketch step 4) and the top-400 wallet tracker (step 5). The data model supports
  multiple leaders so ferall can be added by config later.
- Spot trading, a web UI, multiple follower accounts.

## Anti-goals (failure even if it "works")

- Entering a position Navier opened before the bot started.
- Chasing stale moves after downtime (entering minutes late at a worse price).
- A stop-loss → re-entry loop every 60 seconds.
- Any key in the process that can withdraw funds.
- Fees from tiny rebalances eating the returns.

## Constraints

- Hyperliquid minimum order value is $10 notional. Order sizes must respect each coin's `szDecimals`; prices must
  respect Hyperliquid's tick rules (≤5 significant figures, ≤ `6 - szDecimals` decimals for perps).
- Fees: 0.045% taker, 0.015% maker (base tier).
- Info API and WebSocket are free but rate-limited per IP (weight-based, ~1200/min). The 60s poll is well within it.
- Library: official `hyperliquid-python-sdk` (Info, Exchange, WebSocket).
- Must run unattended on a small always-on Linux VPS.
- Open, Manav's to resolve before funding: Hyperliquid access rules and tax treatment of perp gains in Australia.

## Approaches considered

How to copy moves rather than holdings:

1. **Percentage mirroring (chosen).** Opens/adds: add the same share of equity he added. Trims: cut your copy by
   the same *percentage* he cut his position. Closes: close fully. Trims of a pre-start position he never had copied
   cut 0 from 0, so they're naturally ignored. Driven by comparing position snapshots, not individual fills, so
   missed events are caught by the next poll.
2. **Baseline subtraction.** Record his size at start, copy only the amount above it. Rejected: when he trims it's
   ambiguous whether the trim came from the old or new part.
3. **Replay each fill.** Act on every fill event. Rejected: one dropped WebSocket message leaves the copy wrong
   permanently.

Earlier, Manav also chose moves-from-now-on over "copy current holdings at startup" (see Intent).

## The copy model

Per `(leader, coin)` the bot keeps, in SQLite:

- `leader_prev` — the leader's signed size (coin units, + long / − short) at the last processed snapshot.
- `target` — our intended signed size for this leader's copy of the coin (coin units).
- `locked` — true after our own stop-loss fires on this coin.

On first ever start, `leader_prev` is set to the leader's current sizes and every `target` is 0.

### Triggers

- A `userFills` WebSocket event for the leader → take a fresh snapshot (`clearinghouseState` for leader and
  follower, plus spot USDC balance) and process it.
- Every 60 seconds → same, to catch anything missed.
- Snapshots are processed one at a time (a single asyncio lock), so a fill event and the poll can't race.

### Processing a snapshot, per coin, `prev → now`

Let `E_L` = leader equity, `E_F` = follower equity × `allocation` for this leader, `px` = mid price,
`k = scale × E_F / E_L`.

| Case | Effect on `target` |
|------|--------------------|
| `now == prev` | nothing |
| Close: `now == 0` | `target = 0`, `locked = false` |
| Trim: same sign, `|now| < |prev|` | `target = target × now / prev` |
| Open/add: `prev == 0` or same sign with `|now| > |prev|` | if fresh: `target += k × (now − prev)`; if stale: skip, log |
| Flip: opposite signs | treat as close then open of `now` (open part subject to freshness) |
| `locked` coin, add/open | ignored (stays 0) until he closes or flips |

`k × (now − prev)` in coin units is identical to "the same share of equity": his added notional / his equity ×
your equity. Prices cancel, so no price is needed for sizing (only for USD checks).

Then `leader_prev = now`.

### Freshness (replaces the sketch's `max_lag_seconds` on fills)

A snapshot is **fresh** if the previous successful snapshot was less than `max_lag_seconds` (120) ago, i.e. the bot
was running continuously, so any change it sees happened in the last ~60s. If the gap is larger (bot was down,
network outage), the snapshot is **stale**: opens and adds are skipped and logged; trims, closes and the close half
of a flip are still applied, so we never keep something he's exited.

### From target to orders

Our desired position per coin = sum of `target` over all leaders, then passed through risk (below) to get a capped
desired size. Compare with our actual position `A` (from the exchange in live mode, from the paper ledger in paper
mode). `D = desired − A`.

- If `desired == 0` and `A != 0` → close fully (reduce-only), regardless of size.
- Else skip if `|D| ≤ drift_threshold × |desired|` (15%) — no fee-burning micro-rebalances.
- Else skip and log if `|D| × px < min_order_usd` ($10).
- Else round `D` to `szDecimals` and send it.

Because this compares desired with *actual*, a restart or a partially filled order is corrected on the next pass.
`target` itself is never derived from our actual position, so caps or skipped orders don't corrupt the copy model.

## Risk (risk.py, applied before every order)

All values live in `config.yaml`.

| Setting | Default | Rule |
|---------|---------|------|
| `mode` | `paper` | `tracker` (log + alerts only, no keys), `paper`, or `live` |
| `scale` | 1.0 | multiplies `k` |
| `max_leverage` | 3, cross | set per coin with `update_leverage` before the first order on it |
| `max_total_exposure` | 1.5× equity | if the sum of desired notionals exceeds it, scale down increases; never blocks reductions |
| `max_position_share` | off (null) | optional per-coin cap as a share of equity; disabled by Manav's decision so positions copy at the leader's own percentages |
| `min_order_usd` | 10 | see above |
| `drift_threshold` | 0.15 | see above |
| `own_stop_loss` | 0.25 of entry margin | at 3× that's ≈8.3% adverse price move; see below |
| `daily_loss_kill` | 0.10 of equity | equity down 10% from the UTC-day start → reduce-only until next UTC day, alert |
| `coin_blocklist` | explicit list, plus auto-block when open interest × mark < $50M | blocked coins: no opens/adds; reductions still followed |
| `coin_allowlist` | empty = all | if set, only these coins |
| `order_type` | post-only limit, then market after 20s | see Execution |
| `max_lag_seconds` | 120 | freshness gap, see above |
| `kill_switch` | false | true (or file `KILL` present) → reduce-only, no new exposure |

Decision (Manav, 3 Dec): no per-coin cap for now; copy at the leader's percentages (Navier's BTC short at ~82% of
equity copies at ~82% of ours). `max_total_exposure` (1.5×) still applies as the overall backstop.

### Own stop-loss

When we hold a position, the bot keeps a reduce-only stop-market trigger order on the exchange at the price where the
loss equals `own_stop_loss × margin` (margin = notional / leverage). It lives on the exchange, so it works even if the
bot is down. It's re-placed whenever our size or entry changes. When the bot sees our position gone (or smaller)
without having traded, and the stop's fill is in our fills, it sets `locked = true` for that coin for every leader and
sets `target = 0`. In paper mode the stop is simulated on each snapshot against mid price.

## Execution

`executor.py` (live) and `paper.py` (paper) expose the same interface: `position(coin)`, `equity()`,
`set_leverage(coin, lev)`, `order(coin, signed_size, reduce_only)`, `place_stop(coin, ...)`, `cancel_stop(coin)`.

- **Live:** post-only (ALO) limit at the best bid (buy) / best ask (sell). If not fully filled within 20s, cancel and
  send the remainder as an IOC market order with 1% slippage cap. Agent wallet signs; the main address is the account.
- **Paper:** fills instantly at mid; charges the taker fee (conservative, since a live order may end up taker);
  tracks positions, entry, realised/unrealised PnL and fees in SQLite. Starting paper equity from config (default $200).

## Equity

Equity for both leader and follower = the latest point of Hyperliquid's `portfolio` endpoint
(`accountValueHistory`, "day" series), i.e. the number Hyperliquid's own portfolio page shows. Verified 3 Dec on
Navier's account: it is a **unified account** (`query_user_abstraction_state` → `unifiedAccount`), where perp
`accountValue` ($0.65M) + spot USDC ($4.00M) double-counts; `portfolio` reports $4.15M. His BTC short is therefore
~88% of equity. In paper mode the follower's equity comes from the paper ledger.

## Storage, alerts, report

- **store.py (SQLite):** leader snapshots (per coin per snapshot), leader fills (raw), copy-model state, our orders and
  fills, skips with reason, risk events, daily equity.
- **alerts.py (Telegram bot):** message on every copy, skip, stop, kill-switch, error, and WebSocket reconnect. Alerts
  are best-effort and never block trading.
- **report.py:** daily (00:00 UTC, sent to Telegram, also runnable by hand) — our PnL after fees, fees paid, Navier's
  equity % change over the same day, list of skipped trades and why.

## Files

```
config.yaml      leaders (address, name, allocation), risk settings, mode
.env             HL_AGENT_KEY, HL_ACCOUNT_ADDRESS, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID (never committed)
main.py          asyncio entry: watcher, reconciler loop, daily report
watcher.py       WebSocket userFills subscription per leader, reconnects
state.py         snapshots: positions, equity, mids, asset meta
copy_model.py    the prev→now table above (pure functions)
engine.py        one reconcile pass: snapshot → copy model → risk/sizing → executor → store/alerts
sizing.py        target → order size: risk caps, drift, $10 min, rounding
risk.py          caps, stop-loss price, daily kill, blocklist
executor.py      live orders via agent wallet
paper.py         paper ledger with the executor interface
store.py         SQLite
alerts.py        Telegram
report.py        daily report
tests/           copy model, sizing, risk, paper ledger, using recorded snapshots
deploy/          systemd unit + README steps for a VPS
```

The sketch's `hl-copybot/` folder is the project root here.

## Build order

1. Read-only tracker: watcher, state, store, alerts. Logs every Navier fill and position change. No keys needed.
2. Paper mode: copy model, sizing, risk, paper, report. Run 1–2 weeks against Navier's real trades.
3. Live executor: built and tested on Hyperliquid testnet in this build; Manav flips `mode: live` only after the paper run.

## Left to the builder

- Exact SQLite schema, logging format, Telegram message wording.
- WebSocket reconnect/backoff details; SDK usage specifics.
- Test fixture format for recorded snapshots.
- Python version and dependency pinning (Python 3.11+).
