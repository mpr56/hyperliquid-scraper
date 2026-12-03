# Hyperliquid Copy Bot Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A single Python service that mirrors Navier's Hyperliquid position *changes from now on*, scaled by share of equity, in tracker, paper or live mode, with risk limits, SQLite logging, Telegram alerts and a daily report.

**Architecture:** A synchronous `Engine.run_once()` does one reconcile pass (snapshot leaders and follower → pure copy model → risk caps → order sizing → executor → store/alerts). `main.py` runs it under one lock from three asyncio triggers: leader `userFills` WebSocket events, a 60s poll, and a daily report timer. `PaperExecutor` and `LiveExecutor` share one interface, so the engine doesn't know which mode it's in.

**Tech Stack:** Python 3.12 (`/opt/homebrew/bin/python3.12`, venv at `.venv`), `hyperliquid-python-sdk==0.24.1`, `pyyaml`, `python-dotenv`, `requests` (via SDK), `pytest`, SQLite (stdlib).

**Spec:** `docs/superpowers/specs/2026-12-03-hl-copybot-design.md`. Read it first; the copy-model table and risk table there are normative.

## Global Constraints

- Default `mode: paper`; `live` only by explicit config. `tracker` places no orders and needs no keys.
- Leader: Navier `0xd9012a0c82242b04ee09e45e98b24903f982d975`, allocation 1.0.
- Risk defaults: `scale 1.0`, `max_leverage 3` (cross), `max_total_exposure 1.5`, `max_position_share null` (off), `min_order_usd 10`, `drift_threshold 0.15`, `own_stop_loss 0.25`, `daily_loss_kill 0.10`, `min_open_interest_usd 50_000_000`, `maker_timeout_s 20`, `max_lag_seconds 120`, `poll_seconds 60`, `paper_start_equity 200`.
- Fees: taker 0.00045, maker 0.00015. Paper charges taker on every fill.
- Equity = latest `portfolio` "day" `accountValueHistory` value (never perp accountValue + spot USDC).
- Sizes rounded toward zero to `szDecimals`; prices ≤5 significant figures and ≤ `6 - szDecimals` decimals.
- Never derive `target` from our actual position. Reductions, closes and the close half of flips are never blocked by risk, staleness or the kill switch.
- Only `HL_AGENT_KEY` (agent wallet) is ever loaded; `.env` is git-ignored.
- Alerts are best-effort: a Telegram failure never fails a pass.
- Modules live flat at repo root (as in the sketch); `pyproject.toml` sets `pythonpath = ["."]` for pytest.

## Review Focus

1. **Restart after long downtime where Navier both added and trimmed:** adds are skipped as stale, the trim still scales our target, and no order chases the add. Test: `test_engine_stale_gap_skips_add_follows_trim` (Task 8).
2. **WebSocket fill and 60s poll both fire for the same change:** only one order goes out. Test: `test_engine_second_pass_same_snapshot_no_orders` (Task 8).
3. **Exchange rejects a small reduce-only close (e.g. below $10):** the pass records the error, other coins still trade, and the close retries next pass. Test: `test_engine_executor_error_isolated_per_coin` (Task 8).
4. **API error or timeout mid-pass:** nothing is saved, `last_ok_ms` doesn't advance, an error alert is sent, and the next pass recomputes cleanly. Test: `test_engine_reader_failure_saves_nothing` (Task 8).
5. **Navier trades a coin missing from `markets` (new listing, HIP-3 dex coin) or that is blocklisted:** no crash; opens are skipped with reason, closes still go out if we hold it. Test: `test_desired_unknown_or_blocked_coin_reduce_only` (Task 5).

---

### Task 1: Project scaffold and config

**Files:**
- Create: `pyproject.toml`, `requirements.txt`, `.gitignore`, `.env.example`, `config.yaml`, `config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) Leader(name: str, address: str, allocation: float)`
  - `@dataclass(frozen=True) RiskConfig(scale, max_leverage: int, max_total_exposure, max_position_share: float | None, min_order_usd, drift_threshold, own_stop_loss, daily_loss_kill, min_open_interest_usd, coin_blocklist: tuple[str, ...], coin_allowlist: tuple[str, ...], maker_timeout_s: int, max_lag_seconds: int, poll_seconds: int, kill_switch: bool)` — floats unless noted
  - `@dataclass(frozen=True) Config(mode: Literal["tracker","paper","live"], network: Literal["mainnet","testnet"], leaders: tuple[Leader, ...], risk: RiskConfig, paper_start_equity: float, db_path: str, kill_file: str)`
  - `@dataclass(frozen=True) Secrets(agent_key: str | None, account_address: str | None, telegram_token: str | None, telegram_chat_id: str | None)`
  - `load_config(path: str) -> Config` — raises `ValueError` on bad mode/network, allocation outside (0,1], allocations summing > 1, or a non-0x40-hex address
  - `load_secrets(env: Mapping[str, str] = os.environ) -> Secrets` — reads `HL_AGENT_KEY`, `HL_ACCOUNT_ADDRESS`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`
  - `require_live_secrets(s: Secrets) -> None` — raises `ValueError` if agent key or account address missing

- [ ] **Step 1: Init repo and venv**

```bash
git init && /opt/homebrew/bin/python3.12 -m venv .venv && .venv/bin/pip install -q hyperliquid-python-sdk==0.24.1 pyyaml python-dotenv pytest && .venv/bin/pip freeze > requirements.txt
```
`.gitignore`: `.venv/`, `.env`, `*.db`, `__pycache__/`, `KILL`. `pyproject.toml`: `[tool.pytest.ini_options] pythonpath = ["."]`, `testpaths = ["tests"]`, marker `testnet`. `.env.example` lists the four env vars empty. `config.yaml` holds every Global Constraints default, `mode: paper`, `network: mainnet`, `db_path: copybot.db`, `kill_file: KILL`, and the Navier leader.

- [ ] **Step 2: Write failing tests** in `tests/test_config.py`:
  - `test_load_repo_config_defaults`: `load_config("config.yaml")` → `mode == "paper"`, `risk.max_leverage == 3`, `risk.max_position_share is None`, `leaders[0].address == "0xd9012a0c82242b04ee09e45e98b24903f982d975"`.
  - `test_bad_mode_rejected`, `test_bad_address_rejected`, `test_allocations_over_one_rejected` (write temp yaml via `tmp_path`, expect `ValueError`).
  - `test_secrets_from_env`: `load_secrets({"HL_AGENT_KEY": "0xabc"}).agent_key == "0xabc"`, others `None`; `require_live_secrets` on that raises `ValueError`.
- [ ] **Step 3: Run** `.venv/bin/pytest tests/test_config.py -v` → FAIL (module missing).
- [ ] **Step 4: Implement `config.py`.**
- [ ] **Step 5: Run** same → PASS.
- [ ] **Step 6: Commit** `git add -A && git commit -m "feat: project scaffold and config"`

---

### Task 2: Market/account state reader

**Files:**
- Create: `state.py`, `tests/fixtures/` (recorded JSON), `scripts/record_fixtures.py`
- Test: `tests/test_state.py`

**Interfaces:**
- Produces:
  - `@dataclass(frozen=True) Position(coin: str, szi: float, entry_px: float, unrealized_pnl: float)` (szi signed: + long, − short)
  - `@dataclass(frozen=True) AccountSnapshot(address: str, equity: float, positions: dict[str, Position], time_ms: int)`; `.sizes() -> dict[str, float]` (coin → szi, non-zero only)
  - `@dataclass(frozen=True) Market(coin: str, sz_decimals: int, mid: float, open_interest_usd: float, max_leverage: int)`
  - `parse_account(address: str, user_state: dict, portfolio: list) -> AccountSnapshot` — equity from the `"day"` entry's last `accountValueHistory` point; `time_ms` from `user_state["time"]`
  - `parse_markets(meta_and_ctxs: list) -> dict[str, Market]` — `open_interest_usd = openInterest × markPx`; skip coins with null `midPx` (fall back to `markPx`)
  - `class StateReader(info: hyperliquid.info.Info)`: `account(address) -> AccountSnapshot` (calls `info.user_state` + `info.portfolio`), `markets() -> dict[str, Market]`, `best_bid_ask(coin) -> tuple[float, float]` (from `info.l2_snapshot`)

- [ ] **Step 1: Record fixtures.** `scripts/record_fixtures.py` writes Navier's `user_state`, `portfolio`, and `meta_and_asset_ctxs` (trimmed to BTC, ETH, HYPE plus one coin with OI < $50M) to `tests/fixtures/*.json`. Run it with `.venv/bin/python scripts/record_fixtures.py`.
- [ ] **Step 2: Write failing tests:**
  - `test_parse_account_navier`: BTC `szi` < 0 and ≈ −69.2, HYPE `szi` ≈ −3739, `equity` equals the fixture portfolio day last value (≈ 4.15e6, *not* ≈ 4.65e6), `sizes()` has exactly BTC and HYPE.
  - `test_parse_markets`: BTC `sz_decimals == 5`, `max_leverage == 40`, `open_interest_usd > 50e6`; the low-OI coin `< 50e6`.
- [ ] **Step 3: Run** `.venv/bin/pytest tests/test_state.py -v` → FAIL.
- [ ] **Step 4: Implement `state.py`.**
- [ ] **Step 5: Run** → PASS.
- [ ] **Step 6: Commit** `feat: state reader with recorded fixtures`

---

### Task 3: Copy model

**Files:**
- Create: `copy_model.py`
- Test: `tests/test_copy_model.py`

**Interfaces:**
- Produces:
  - `@dataclass CoinCopy(leader_prev: float = 0.0, target: float = 0.0, locked: bool = False)`
  - `@dataclass(frozen=True) CopyEvent(coin: str, kind: Literal["open","add","trim","close","flip","skip_stale","skip_locked"], leader_prev: float, leader_now: float, target_before: float, target_after: float)`
  - `init_state(leader_sizes: dict[str, float]) -> dict[str, CoinCopy]` — `leader_prev` = sizes, `target` 0
  - `apply_snapshot(state: dict[str, CoinCopy], leader_sizes: dict[str, float], k: float, fresh: bool) -> tuple[dict[str, CoinCopy], list[CopyEvent]]` — pure (returns new state); implements the spec table exactly; coins in either dict are processed; afterwards `leader_prev = now` for every coin, and coins with `leader_prev == 0 and target == 0 and not locked` are dropped
  - `lock(state, coin) -> dict[str, CoinCopy]` — `target = 0`, `locked = True` (creates entry if absent, keeping `leader_prev`)
  - `compute_k(scale: float, follower_equity: float, allocation: float, leader_equity: float) -> float`

- [ ] **Step 1: Write failing tests** (k = 1e-4 unless noted):
  - `test_preexisting_ignored`: `init_state({"BTC": -69.2})`, same sizes → no events, target 0.
  - `test_open_fresh`: `{} → {"ETH": 10}` → target `0.001`, kind `open`.
  - `test_add_to_preexisting_copies_delta`: prev BTC −69.2, now −79.2 → target `-0.001`, kind `add`.
  - `test_trim_scales_proportionally`: state BTC prev −80, target −0.004; now −60 → target `-0.003`, kind `trim`.
  - `test_trim_preexisting_is_noop`: prev −69.2 target 0, now −50 → target 0, kind `trim`.
  - `test_close_zeros_and_unlocks`: locked BTC, now 0 → target 0, `locked False`, kind `close`.
  - `test_flip_fresh`: prev −10 target −0.001, now +5 → target `+0.0005`, kind `flip`.
  - `test_flip_stale_only_closes`: same with `fresh=False` → target 0.
  - `test_stale_add_skipped_then_trim_uses_new_prev`: prev 10 target 0.001, now 20 stale → target 0.001 (`skip_stale`), `leader_prev == 20`; then now 10 fresh → target `0.0005`.
  - `test_locked_ignores_adds`: locked, prev −10, now −20 → target 0, kind `skip_locked`.
  - `test_compute_k`: `compute_k(1.0, 200, 1.0, 4e6) == 5e-5`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_copy_model.py -v` → FAIL.
- [ ] **Step 3: Implement `copy_model.py`** (use `pytest.approx` in tests; float compare with `math.isclose` for `now == prev`).
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: percentage-mirroring copy model`

---

### Task 4: Store (SQLite)

**Files:**
- Create: `store.py`
- Test: `tests/test_store.py`

**Interfaces:**
- Consumes: `CoinCopy`, `CopyEvent` (Task 3), `AccountSnapshot` (Task 2)
- Produces `class Store(path: str)` (creates schema on open; `":memory:"` allowed):
  - `load_copy_state(leader: str) -> dict[str, CoinCopy] | None` (None = leader never seen) / `save_copy_state(leader: str, state: dict[str, CoinCopy]) -> None` (replaces that leader's rows)
  - `meta_get(key: str) -> str | None` / `meta_set(key: str, value: str) -> None`
  - `record_leader_fill(leader: str, fill: dict) -> None` (dedupe on fill `hash`+`tid`)
  - `record_leader_snapshot(leader: str, snap: AccountSnapshot) -> None`
  - `record_event(leader: str, ev: CopyEvent, time_ms: int) -> None`
  - `record_order(time_ms: int, mode: str, coin: str, size: float, px: float | None, fee: float, reduce_only: bool, status: str, error: str | None) -> None`
  - `record_skip(time_ms: int, coin: str, reason: str, delta: float) -> None`
  - `record_risk_event(time_ms: int, kind: str, detail: str) -> None`
  - `record_equity(time_ms: int, who: str, equity: float) -> None` (`who` = `"follower"` or leader name)
  - Report queries: `equity_series(who: str, start_ms: int, end_ms: int) -> list[tuple[int, float]]`, `orders_between(start_ms, end_ms) -> list[dict]`, `skips_between(start_ms, end_ms) -> list[dict]`
- All writes commit immediately (single connection, `check_same_thread=False`, guarded by a `threading.Lock`).

- [ ] **Step 1: Write failing tests:** `test_copy_state_roundtrip` (unknown leader → `None`; save/load equal, including `locked`), `test_meta_roundtrip`, `test_leader_fill_dedupe` (same fill twice → one row), `test_equity_series_window`, `test_orders_and_skips_between`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_store.py -v` → FAIL.
- [ ] **Step 3: Implement `store.py`.**
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: sqlite store`

---

### Task 5: Risk and sizing

**Files:**
- Create: `risk.py`, `sizing.py`
- Test: `tests/test_risk.py`, `tests/test_sizing.py`

**Interfaces:**
- Consumes: `RiskConfig` (Task 1), `Market` (Task 2)
- Produces in `risk.py`:
  - `restrict_to_reduce(target: float, current: float) -> float` — 0 if signs differ or target is 0; else sign(current) × min(|target|, |current|); if current is 0 → 0
  - `desired_sizes(targets: dict[str, float], current: dict[str, float], markets: dict[str, Market], equity: float, risk: RiskConfig, reduce_only_mode: bool) -> tuple[dict[str, float], list[tuple[str, str]]]` — returns desired sizes for every coin in targets ∪ current, plus `(coin, reason)` notes. Order of rules: (a) coin missing from markets, blocklisted, outside non-empty allowlist, or `open_interest_usd < min_open_interest_usd` → `restrict_to_reduce`; (b) `reduce_only_mode` → `restrict_to_reduce` for all; (c) `max_position_share` (if not None) caps |desired| × mid ≤ share × equity; (d) total exposure: if Σ|desired|×mid > `max_total_exposure` × equity, scale only the *increase* part of each coin (`current + f × (desired − current)` where |desired| > |current| and same sign or current 0) by one factor f ∈ [0,1] so the total equals the cap (f = 0 if reductions alone exceed it)
  - `stop_price(szi: float, entry_px: float, leverage: int, own_stop_loss: float) -> float` — short: `entry × (1 + sl/lev)`; long: `entry × (1 − sl/lev)`
  - `daily_kill_hit(day_start_equity: float, equity: float, limit: float) -> bool` — `equity <= day_start_equity × (1 − limit)`
- Produces in `sizing.py`:
  - `@dataclass(frozen=True) OrderIntent(coin: str, size: float, reduce_only: bool, reason: str)` (size = signed delta in coin units)
  - `@dataclass(frozen=True) Skip(coin: str, reason: Literal["drift","below_min","rounds_to_zero"], delta: float)`
  - `round_size(sz: float, sz_decimals: int) -> float` (toward zero)
  - `round_price(px: float, sz_decimals: int) -> float` (5 sig figs, then ≤ `6 − sz_decimals` decimals)
  - `plan_orders(desired: dict[str, float], current: dict[str, float], markets: dict[str, Market], risk: RiskConfig) -> tuple[list[OrderIntent], list[Skip]]` — per the spec "From target to orders"; `reduce_only=True` whenever |current + D| ≤ |current| and same sign or zero; a sign-crossing delta is split into a reduce-only close then an opening intent

- [ ] **Step 1: Write failing tests** (`tests/test_risk.py`):
  - `test_restrict_to_reduce` cases: (−0.002, −0.001) → −0.001; (0.001, −0.001) → 0; (−0.0005, −0.001) → −0.0005; (0.001, 0) → 0.
  - `test_desired_unknown_or_blocked_coin_reduce_only`: target opens a coin absent from markets → 0 with note; blocklisted coin held at −0.01 with target −0.02 → −0.01; low-OI coin target 5 current 0 → 0.
  - `test_reduce_only_mode_never_grows`.
  - `test_position_share_off_by_default`: BTC desired at 88% of equity unchanged when `max_position_share is None`; capped to 60% when 0.6.
  - `test_total_exposure_scales_increases_only`: equity 200, current BTC notional 250 held, new ETH desired notional 100 → ETH scaled to 50 (cap 300), BTC untouched.
  - `test_stop_price`: `stop_price(-0.003, 60000, 3, 0.25) == pytest.approx(65000)`; long `entry 100` → `91.6667`.
  - `test_daily_kill`: (200, 180, 0.10) → True; (200, 181, 0.10) → False.
- [ ] **Step 2: Write failing tests** (`tests/test_sizing.py`):
  - `test_round_size_toward_zero`: `round_size(-0.0031239, 5) == -0.00312`.
  - `test_round_price`: `round_price(52938.47, 5) == 52938.0`; `round_price(31.234567, 2) == 31.235`.
  - `test_drift_skip`: desired −0.0030, current −0.0028 → no intent, Skip `drift`.
  - `test_below_min_skip`: delta notional $9 → Skip `below_min`.
  - `test_full_close_exempt_from_min`: desired 0, current notional $4 → reduce-only intent closing all.
  - `test_open_from_zero`: desired −0.003 BTC at mid 53000 → intent size −0.003, `reduce_only False`.
  - `test_flip_splits_into_close_and_open`.
- [ ] **Step 3: Run** `.venv/bin/pytest tests/test_risk.py tests/test_sizing.py -v` → FAIL.
- [ ] **Step 4: Implement `risk.py` and `sizing.py`.**
- [ ] **Step 5: Run** → PASS.
- [ ] **Step 6: Commit** `feat: risk caps and order sizing`

---

### Task 6: Executor interface and paper executor

**Files:**
- Create: `executor.py` (interface + `Fill` only in this task), `paper.py`
- Test: `tests/test_paper.py`

**Interfaces:**
- Consumes: `Position`, `Market` (Task 2), `OrderIntent` (Task 5), `Store.meta_get/meta_set` (Task 4)
- Produces in `executor.py`:
  - `@dataclass(frozen=True) Fill(coin: str, size: float, px: float, fee: float, time_ms: int, oid: int | None)`
  - `class Executor(Protocol)`: `positions() -> dict[str, Position]`; `equity() -> float`; `ensure_leverage(coin: str, leverage: int) -> None`; `execute(intent: OrderIntent, market: Market) -> Fill | None`; `sync_stop(coin: str, position: Position | None, stop_px: float | None, market: Market) -> None`; `stopped_coins(markets: dict[str, Market]) -> set[str]`; `mark(markets: dict[str, Market]) -> None` (refresh prices for equity/uPnL; no-op live)
- Produces in `paper.py`: `class PaperExecutor(store: Store, start_equity: float, taker_fee: float = 0.00045)`. Ledger (cash, positions with avg entry, stops) persisted as JSON in meta key `paper_ledger` after every change. Fills at `market.mid`, fee = |size| × mid × taker_fee, deducted from cash; realised PnL added to cash on reductions. `equity() = cash + Σ uPnL at last marks`. `stopped_coins` closes (at the stop price, with taker fee) every position whose mark crossed its stop, removes the stop, and returns those coins.

- [ ] **Step 1: Write failing tests:**
  - `test_open_and_equity`: start 200; short 0.003 BTC at 53000 → cash `200 − 0.003×53000×0.00045`; mark to 52000 → equity = cash + 3.0.
  - `test_reduce_realises_pnl`: short 0.003 @53000, buy 0.001 @52000 → cash up by 1.0 minus fees; remaining −0.002 entry 53000.
  - `test_stop_triggers_and_closes`: short 0.003 @60000, `sync_stop(..., stop_px=65000)`; mark mid 65100 → `stopped_coins == {"BTC"}`, position gone, loss ≈ 0.003×5000 + fees.
  - `test_ledger_persists`: new `PaperExecutor` on the same store sees the same positions and cash.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_paper.py -v` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: paper executor`

---

### Task 7: Telegram alerts

**Files:**
- Create: `alerts.py`
- Test: `tests/test_alerts.py`

**Interfaces:**
- Produces: `class Alerts(token: str | None, chat_id: str | None, post: Callable = requests.post)`; `send(text: str) -> None` — POST `https://api.telegram.org/bot{token}/sendMessage` with `{"chat_id", "text", "disable_web_page_preview": True}`, `timeout=5`; no token → `logging.info` only; any exception/non-200 → `logging.warning`, never raises. Text over 4000 chars is truncated.
- Formatting helpers (pure, tested): `fmt_event(leader: str, ev: CopyEvent) -> str`, `fmt_fill(mode: str, f: Fill) -> str`, `fmt_skip(s: Skip) -> str`.

- [ ] **Step 1: Write failing tests:** `test_send_posts_payload` (fake `post` records url/json), `test_send_swallows_errors` (fake raises → no exception), `test_no_token_noop`, `test_fmt_event_mentions_coin_and_kind`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: telegram alerts`

---

### Task 8: Engine (one reconcile pass)

**Files:**
- Create: `engine.py`
- Test: `tests/test_engine.py` (fake reader + `PaperExecutor` on `":memory:"` store + recording alerts)

**Interfaces:**
- Consumes: everything above.
- Produces:
  - `@dataclass(frozen=True) PassResult(fresh: bool, events: list[CopyEvent], intents: list[OrderIntent], fills: list[Fill], skips: list[Skip], errors: list[str], reduce_only: bool)`
  - `class Engine(cfg: Config, store: Store, reader: StateReaderLike, executor: Executor | None, alerts: Alerts, now_ms: Callable[[], int])` where `StateReaderLike` is a Protocol with `account(address)` and `markets()`
  - `Engine.run_once(trigger: str) -> PassResult`

Pass order (normative):
1. `markets = reader.markets()`; leader snapshots via `reader.account`; if `executor`: `executor.mark(markets)`, follower positions and equity from executor; in tracker mode follower equity = `paper_start_equity` (hypothetical sizing for alerts). Any exception here → `alerts.send` error, re-raise; nothing saved.
2. `fresh = last_ok_ms is None or now − last_ok_ms < max_lag_seconds × 1000` (meta `last_ok_ms`).
3. Per leader: record snapshot and equity; `load_copy_state` → if `None`, `init_state(sizes)` and alert "baseline: ignoring existing positions …" (no events); else `apply_snapshot(state, sizes, compute_k(...), fresh)`; record and alert each event.
4. If `executor`: `stopped = executor.stopped_coins(markets)`; `lock` that coin in every leader's state; record risk event, alert.
5. Daily kill: meta `day_start:<YYYY-MM-DD UTC>` set to follower equity on the first pass of the day; `reduce_only = risk.kill_switch or os.path.exists(kill_file) or daily_kill_hit(...)`; alert once per day when the kill first hits (meta flag).
6. If `executor`: targets = Σ over leaders; `desired_sizes` → `plan_orders`; for each intent: `ensure_leverage(coin, max_leverage)` (once per coin per process), `execute`, record order, alert fill; a per-intent exception is recorded with status `error`, alerted, and appended to `errors`, and the loop continues. Skips: record and alert only `below_min`/`rounds_to_zero` for coins that had a CopyEvent this pass; `drift` is never alerted.
7. If `executor`: for every held position `sync_stop(coin, pos, stop_price(pos.szi, pos.entry_px, max_leverage, own_stop_loss), market)`; for coins no longer held `sync_stop(coin, None, None, market)`.
8. `save_copy_state` for every leader, `record_equity("follower", …)`, then `meta_set("last_ok_ms", now)` last.

- [ ] **Step 1: Write failing tests** (fake reader returns a controllable `AccountSnapshot` for Navier at equity 4e6 and fixed markets; paper start 200; `now_ms` controllable):
  - `test_engine_first_pass_baselines`: Navier holds BTC −69.2 → no intents, alert contains "baseline", paper positions empty.
  - `test_engine_open_copies_scaled`: next pass Navier adds ETH +100 (mid 3000) → one intent ETH `+0.005` (k = 200/4e6), paper holds ETH 0.005.
  - `test_engine_second_pass_same_snapshot_no_orders`: repeat the same snapshot → zero intents.
  - `test_engine_close_follows`: Navier ETH → 0 → reduce-only close, paper flat.
  - `test_engine_stale_gap_skips_add_follows_trim`: baseline, then fresh open Navier ETH +400 → paper ETH 0.02 ($60); advance clock 10 min; ETH 400 → 1200 → event `skip_stale`, no intent; then (fresh, 60s later) 1200 → 600 → paper ETH 0.01.
  - `test_engine_stop_locks_coin`: paper ETH short, mark through stop → coin locked, Navier adds ETH again → `skip_locked`, no reopen.
  - `test_engine_executor_error_isolated_per_coin`: executor wrapper raises for ETH only → BTC intent still executed, `errors` has one entry, ETH retried and succeeds next pass.
  - `test_engine_reader_failure_saves_nothing`: reader raises → exception propagates, `last_ok_ms` unchanged, error alert sent.
  - `test_engine_kill_file_reduce_only`: `KILL` file present → adds produce no intents, closes still do.
  - `test_engine_tracker_mode_no_executor`: `executor=None` → events alerted, no intents.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_engine.py -v` → FAIL.
- [ ] **Step 3: Implement `engine.py`.**
- [ ] **Step 4: Run** full suite `.venv/bin/pytest -v` → PASS.
- [ ] **Step 5: Commit** `feat: reconcile engine`

---

### Task 9: Watcher and main loop (tracker + paper runnable)

**Files:**
- Create: `watcher.py`, `main.py`
- Test: `tests/test_watcher.py`

**Interfaces:**
- Consumes: `Engine.run_once`, `Store.record_leader_fill`, `Config`, `Secrets`
- Produces:
  - `class LeaderWatcher(base_url: str, leaders: tuple[Leader, ...], on_fill: Callable[[str, dict], None])`: `start()`, `stop()`, `alive() -> bool`. Uses `Info(base_url, skip_ws=False).subscribe({"type": "userFills", "user": addr}, cb)` per leader; `handle_message(leader_name: str, msg: dict)` (public for tests) ignores messages with `data.isSnapshot == True` except for recording, and calls `on_fill(leader_name, fill)` for each fill.
  - `main.py`: `python main.py [--config config.yaml] [--once]`. Loads `.env` via `python-dotenv`, builds `StateReader`, `Store`, executor by mode (`tracker` → None, `paper` → `PaperExecutor`, `live` → `LiveExecutor` after `require_live_secrets`), `Engine`. Async tasks: (a) poll every `poll_seconds` → `run_once("poll")`; (b) fill queue (watcher callback → `loop.call_soon_threadsafe(queue.put_nowait, …)`) → record fill, `run_once("fill")`, coalescing a burst within 1s into one pass; (c) watcher health every 30s: if not `alive()`, recreate and alert "websocket reconnected"; (d) daily report at 00:05 UTC (Task 11 hooks in). All `run_once` calls go through one `asyncio.Lock` and `asyncio.to_thread`. Exceptions from a pass are logged and alerted; the loop continues. `--once` runs one pass and exits. SIGINT/SIGTERM stop cleanly.

- [ ] **Step 1: Write failing tests:** `test_snapshot_message_not_forwarded`, `test_fill_message_forwarded_per_fill` (call `handle_message` directly with a recorded-shape `userFills` message).
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Live smoke (tracker):** set `mode: tracker` in a copy `config.tracker.yaml`, run `.venv/bin/python main.py --config config.tracker.yaml --once` → log shows baseline with BTC and HYPE and exits 0. Then run without `--once` for 3 minutes → at least 3 poll passes logged, no errors.
- [ ] **Step 6: Live smoke (paper):** `.venv/bin/python main.py --once` twice → second pass logs `fresh=True`, zero intents (Navier's existing positions are not copied).
- [ ] **Step 7: Commit** `feat: watcher and main loop`

---

### Task 10: Live executor (agent wallet), tested on testnet

**Files:**
- Modify: `executor.py` (add `LiveExecutor`)
- Test: `tests/test_executor_live.py` (unit, fake `Exchange`/`Info`), `tests/test_testnet.py` (marked `testnet`, skipped unless `HL_TESTNET_AGENT_KEY` and `HL_TESTNET_ACCOUNT` set)

**Interfaces:**
- Produces: `class LiveExecutor(exchange: Exchange, info: Info, reader: StateReader, account_address: str, maker_timeout_s: int = 20, sleep: Callable = time.sleep)` built in `main.py` with `Exchange(eth_account.Account.from_key(agent_key), base_url, account_address=account_address)`.
  - `positions()/equity()` via `reader.account(account_address)`.
  - `ensure_leverage` → `exchange.update_leverage(leverage, coin, is_cross=True)`.
  - `execute`: post-only `{"limit": {"tif": "Alo"}}` at best bid (buy) / best ask (sell) from `reader.best_bid_ask`, `round_price`d; poll `info.query_order_by_oid` every 1s up to `maker_timeout_s`; then cancel and send the unfilled remainder as `{"limit": {"tif": "Ioc"}}` at `round_price(mid × (1 ± 0.01))`; both legs keep `intent.reduce_only`. If the ALO is rejected (would cross), go straight to IOC. Returns an aggregated `Fill` (VWAP, summed fee from `info.user_fills_by_time` for the oids) or `None` if nothing filled. Exchange `status: err` responses raise `RuntimeError(message)`.
  - `sync_stop`: keeps at most one of our stop orders per coin (oid stored in memory, recovered at start from `info.frontend_open_orders` entries with `isTrigger` and `reduceOnly`). Re-places only if size or trigger price changed by > 0.1%. Order: `{"trigger": {"triggerPx": px, "isMarket": True, "tpsl": "sl"}}`, `reduce_only=True`, limit px `round_price(px × 1.1)` for buys / `× 0.9` for sells.
  - `stopped_coins`: fills since the last call (`info.user_fills_by_time(account, since)`) whose `oid` is one of our stop oids → those coins.
  - `mark`: no-op.

- [ ] **Step 1: Write failing unit tests** with a fake exchange: `test_alo_filled_no_ioc`, `test_alo_timeout_falls_back_to_ioc_remainder` (ALO fills 40%, IOC gets 60%), `test_alo_rejected_goes_ioc`, `test_reduce_only_propagates`, `test_error_status_raises`, `test_sync_stop_replaces_only_on_change`, `test_stopped_coins_from_stop_oid_fills`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_executor_live.py -v` → FAIL. **Step 3: Implement.** **Step 4: Run** → PASS.
- [ ] **Step 5: Testnet test** `test_testnet_open_stop_close`: on testnet, open the $11 minimum ETH long, assert position exists and a stop is listed in open orders, close with a reduce-only intent, assert flat and stop removed. Run with `.venv/bin/pytest -m testnet -v` after Manav supplies testnet agent credentials; if none are supplied, report it as skipped (not passed).
- [ ] **Step 6: Commit** `feat: live executor via agent wallet`

---

### Task 11: Daily report

**Files:**
- Create: `report.py`; Modify: `main.py` (hook daily task)
- Test: `tests/test_report.py`

**Interfaces:**
- Consumes: `Store.equity_series`, `orders_between`, `skips_between`
- Produces: `build_report(store: Store, day: datetime.date, leader_names: list[str], mode: str) -> str` — UTC day window; lines: our equity start → end and % change; fees paid (Σ order fees); for each leader, equity % change over the same window; count of filled orders; skipped trades grouped by coin and reason. CLI: `python report.py [--date YYYY-MM-DD]` prints it.

- [ ] **Step 1: Write failing test** `test_report_numbers`: seed follower equity 200 → 210, Navier 4.0e6 → 4.2e6, two orders with fees 0.05 and 0.03, one `below_min` skip on HYPE → text contains `+5.00%` for us, `+5.00%` for Navier, `fees $0.08`, `HYPE` and `below_min`.
- [ ] **Step 2: Run** → FAIL. **Step 3: Implement**, and in `main.py` send `build_report` for the previous UTC day at 00:05 UTC. **Step 4: Run** → PASS.
- [ ] **Step 5: Commit** `feat: daily report`

---

### Task 12: Deployment and README

**Files:**
- Create: `deploy/copybot.service`, `README.md`

- [ ] **Step 1:** `deploy/copybot.service`: systemd unit running `/opt/hl-copybot/.venv/bin/python main.py` in `/opt/hl-copybot`, `Restart=always`, `RestartSec=10`, `EnvironmentFile=/opt/hl-copybot/.env`.
- [ ] **Step 2:** `README.md` covering: setup (venv, `.env` from `.env.example`, Telegram bot via @BotFather and getting the chat id); modes and the build order (tracker → paper 1–2 weeks → live); how to create and approve the agent wallet in Hyperliquid's API page, and that only the agent key goes in `.env`; the kill switch (`touch KILL`); reading the daily report; the open questions (Australian access and tax) from the spec.
- [ ] **Step 3: Verify** the full suite `.venv/bin/pytest -v` passes (testnet tests skipped unless credentials are set) and `.venv/bin/python main.py --once` exits 0 in paper mode.
- [ ] **Step 4: Commit** `docs: deployment and readme`
