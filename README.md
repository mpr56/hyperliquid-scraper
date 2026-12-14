# hl-copybot

Copies **Navier's** Hyperliquid position changes onto your own account, scaled to your equity. It only copies moves
he makes **after the bot starts**. Positions he already held are ignored, because you can't know whether he's near
his exit on them.

Design: [docs/superpowers/specs/2026-12-03-hl-copybot-design.md](docs/superpowers/specs/2026-12-03-hl-copybot-design.md)

## How it copies

| Navier does | You do |
|---|---|
| opens or adds | add the same share of your equity (e.g. adds 5% of his account -> you add 5% of yours) |
| trims X% | trim X% of your copy (trims of positions you never copied do nothing) |
| closes | close |
| flips | close, then open the new side |

The bot checks on every leader fill (WebSocket) and every 60s. Leaders often fill one order in several pieces
over a few seconds, so after a fill the bot waits until the leader has been quiet for `fill_settle_seconds` (15s,
at most `fill_settle_max_seconds`, 45s) and places one order for the total. Hyperliquid fees are a percentage of
trade size, so this doesn't change fees; it means fewer orders, fewer under-$10 skips and one Telegram message
per move. Hyperliquid closes websockets every few hours; the bot reconnects silently and only messages you if the
feed stays down for 5 minutes or the API stays unreachable. Each check compares what you *should* hold with what you
*do* hold and trades only the difference, so missed events and restarts can't double you up.

If the bot was down more than `max_lag_seconds` (120s), it **won't chase** opens/adds that happened meanwhile, but it
still follows trims and closes.

## Setup

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env        # fill in what your mode needs (below)
.venv/bin/pytest            # 90+ tests, all should pass
```

**Telegram alerts (optional but recommended):** message @BotFather -> `/newbot` -> copy the token into
`TELEGRAM_BOT_TOKEN`. Send your new bot any message, then open
`https://api.telegram.org/bot<TOKEN>/getUpdates` and copy `message.chat.id` into `TELEGRAM_CHAT_ID`.
Without these, alerts only go to the log.

## Modes: run them in this order

`mode` in `config.yaml`:

1. **`tracker`**: logs every Navier fill and position change and sends alerts. Needs no keys.
   `python main.py --config config.tracker.yaml`
2. **`paper`** (default) — simulated fills at mid plus `paper_slippage_bps`, with the taker fee charged, starting
   from `paper_start_equity` ($1,000). Run it 1–2 weeks. Each morning (00:05 UTC) the daily report compares your
   paper PnL, per leader, with each leader's own PnL and lists skipped trades. `python main.py`
3. **`live`** — real orders. Only after paper looks right:
   1. Fund the account with $200–$500 USDC.
   2. On app.hyperliquid.xyz -> **API** -> create an API (agent) wallet and approve it from your main wallet.
      An agent wallet **can trade but cannot withdraw**.
   3. Put the agent's private key in `HL_AGENT_KEY` and your **main** wallet address in `HL_ACCOUNT_ADDRESS`.
      Never put your main wallet's key anywhere.
   4. Set `mode: live` **and a new `db_path`** (e.g. `copybot-live.db`), then **watch the first few copies by
      hand**. The bot refuses to run live on the paper database, because replaying weeks-old paper copies into a
      fresh live account would mean buying them all at today's price. The live run starts with its own baseline.

`python main.py --once` runs a single pass and exits (handy for checking config).

The first ever pass for a leader records a *baseline* (his current positions) and copies nothing. To re-baseline,
use a fresh `db_path`.

## Risk settings (`config.yaml` -> `risk`)

| Setting | Default | Meaning |
|---|---|---|
| `scale` | 1.0 | 0.5 halves every copy |
| `max_leverage` | 3 (cross) | set per coin before the first order |
| `max_total_exposure` | 1.5 | total notional cap, x equity; only scales *increases* |
| `max_leader_exposure` | 1.0 | cap on one leader's whole copy, x his slice (`allocation` x equity). Applied when he opens or adds: the part past the cap is skipped for good, and nothing is trimmed on price moves |
| `max_position_share` | 0.3 | per-coin cap, share of equity |
| `min_order_usd` | 10 | Hyperliquid minimum; smaller changes are skipped and logged (full closes always go) |
| `own_stop_loss` | 0.25 | exchange-side stop at −25% of entry margin (≈ 8.3% price move at 3x). After it fires the coin stays locked until Navier closes or flips |
| `daily_loss_kill` | 0.10 | −10% on the UTC day -> reduce-only until tomorrow |
| `min_open_interest_usd` | 2M | dead-coin floor: no new exposure below it |
| `max_order_share_of_volume` | 0.001 | skip an increase bigger than 0.1% of the coin's 24h volume |
| `paper_slippage_bps` | BTC/ETH 3, default 15 | paper fills at mid ± this (paper mode only) |
| `coin_blocklist` / `coin_allowlist` | empty | |
| `maker_timeout_s` | 20 | post-only at the touch first, then IOC market for the rest |
| `max_lag_seconds` | 120 | see "won't chase" above |
| `kill_switch` | false | true = reduce-only |

Sizes: each leader's copy target is snapped to the coin's size grid before trading, so a copy that is opened and
later closed trades back exactly what it bought. There is no drift threshold: targets only move when a leader trades,
so the $10 minimum is the only filter.

**Blocked means skipped for good.** An open or add on a coin that is blocked at the time (thin market, too big
for its volume, blocklist, reduce-only mode) is dropped from that leader's copy. It is not saved up and opened
later at a different price when the coin unblocks.

**Emergency stop:** `touch KILL` in the bot's directory. The bot goes reduce-only: it still follows Navier's
trims and closes but never adds, and adds made meanwhile are not caught up later. Delete the file to resume. To flatten everything, close positions in the
Hyperliquid UI and stop the service.

## Daily report

Sent to Telegram at 00:05 UTC. Run by hand with `python report.py [--date YYYY-MM-DD]`.

```
Daily report 2026-12-10 (UTC) · paper
You: $991.06 → $1,029.11 (+3.84%)
  navier sleeve: +$31.20 (+6.3%) · his PnL +22.9%*
  ferall sleeve: +$6.85 (+1.4%) · his PnL +2.9%
  * includes positions held before the bot started
Orders: 3 filled · fees $0.11
Skipped: XMR thin_market x1 · ZEC rounds_to_zero x1
```

- **Sleeve**: a virtual book holding exactly that leader's copy targets at mid, with no caps, netting with other
  leaders, rounding or fees. The % is of his slice of your equity. The gap to "You" is what caps, minimums and fees
  cost.
- **His PnL**: the change in his all-time PnL divided by his equity at the start of the day, so deposits and
  withdrawals don't count. `*` means he still held positions from before the bot started: they count in his PnL
  but were never copied (on purpose, to avoid buying into old trades at worse prices).
- **Skipped** codes: `thin_market`, `order_too_big`, `blocklist`, `not_allowlisted`, `no_market`, `reduce_only`,
  `leader_cap`, `coin_cap`, `total_cap`, `below_min`, `rounds_to_zero`, `stale`, `locked`.

## Alerts

One message per coin per pass. The dot follows the **leader's** move: 🟢 he added exposure, 🔴 he reduced it,
⚪ nothing was traded for it. "His copy" is how his move changed his share of your position; "Net" appears when
another leader holds the same coin and shows your whole position before and after.

```
🟢 ferall opened BTC long
Him: flat → 1 BTC (+$47k, 19% of his account)
His copy: +0.00211 BTC long
You: bought 0.00211 BTC @ $47,184 = $99.56
Net BTC: short 0.0091 → short 0.00699 (offsets navier)
Paper balance: $1,025.97
```

## Deploy (always-on server)

Plan: EC2 on free credits while paper trading, Lightsail ($5/mo) once live. Same steps on both.

**1. Create the server** (Ubuntu **24.04 LTS** image):
- **EC2:** Launch instance -> Ubuntu Server 24.04 -> `t3.micro` or `t4g.micro` (both free-tier eligible) ->
  create a key pair and download the `.pem` -> network: allow SSH **from My IP** only -> 20 GB disk -> Launch.
  No other inbound ports are needed; the bot only makes outbound connections.
- **Lightsail:** Create instance -> Linux -> OS only -> Ubuntu 24.04 -> $5 plan -> download the default SSH key.

**2. Deploy from your laptop** (first install and every update after):

```bash
deploy/push.sh ubuntu@<server-public-ip> ~/Downloads/<your-key>.pem
```

This copies the code (plus your local `.env` if you have one), installs Python deps, runs the tests on the
server, and starts the `copybot` systemd service (auto-restarts on crash and reboot). Updates keep the server's
database, `.env` and `KILL` file.

**3. Check it:**

```bash
ssh -i <key>.pem ubuntu@<ip>
sudo journalctl -u copybot -f                       # live log
sudo -u copybot nano /opt/hl-copybot/.env           # add Telegram / keys, then:
sudo systemctl restart copybot
cd /opt/hl-copybot && sudo -u copybot .venv/bin/python report.py   # yesterday's report
```

Emergency stop on the server: `sudo -u copybot touch /opt/hl-copybot/KILL` (reduce-only) or
`sudo systemctl stop copybot`.

**Moving EC2 -> Lightsail:** run `push.sh` against the new server, then copy the database across if you want the
history (`scp` `/opt/hl-copybot/*.db` while both services are stopped), then terminate the EC2 instance.

## Testnet check of live orders

The live executor has a real-order test on Hyperliquid testnet (opens ~$11 of ETH, places the stop, closes):

```bash
HL_TESTNET_AGENT_KEY=0x... HL_TESTNET_ACCOUNT=0x... .venv/bin/pytest -m testnet -v
```

Get testnet USDC at app.hyperliquid-testnet.xyz and create a testnet API wallet there.

## Open questions before funding

- Whether Hyperliquid's access rules allow you to use it from Australia, and how Australia taxes perp gains.
- Is Navier's few-large-BTC-positions style diversified enough, or should ferall be added first?
  Adding a leader is a config entry with an `allocation` (allocations must sum to ≤ 1).
- Copying Navier's TP/SL orders is not implemented. You get his fills plus your own stop.
