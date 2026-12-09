"""One reconcile pass: snapshot -> copy model -> risk -> sizing -> executor -> store/alerts."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Protocol

from alerts import Move, Outcome, fmt_baseline, fmt_fill, fmt_moves, short_error
from config import Config
from copy_model import CopyEvent, apply_snapshot, compute_k, init_state, lock
from executor import Executor, Fill
from risk import daily_kill_hit, desired_sizes, stop_price
from sizing import OrderIntent, Skip, plan_orders
from state import AccountSnapshot, Market
from store import Store

log = logging.getLogger("copybot.engine")


class ReadError(Exception):
    """Reading Hyperliquid failed; nothing was saved or traded. The caller retries and decides when to alert."""


class StateReaderLike(Protocol):
    def account(self, address: str) -> AccountSnapshot: ...
    def markets(self) -> dict[str, Market]: ...


class AlertsLike(Protocol):
    def send(self, text: str) -> None: ...


@dataclass(frozen=True)
class PassResult:
    fresh: bool
    events: list[CopyEvent] = field(default_factory=list)
    intents: list[OrderIntent] = field(default_factory=list)
    fills: list[Fill] = field(default_factory=list)
    skips: list[Skip] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    reduce_only: bool = False


class Engine:
    def __init__(self, cfg: Config, store: Store, reader: StateReaderLike, executor: Executor | None,
                 alerts: AlertsLike, now_ms: Callable[[], int]) -> None:
        self.cfg = cfg
        self.store = store
        self.reader = reader
        self.executor = executor
        self.alerts = alerts
        self.now_ms = now_ms
        self._leverage_set: set[str] = set()
        self._order_alerts: dict[str, str] = {}

    def run_once(self, trigger: str) -> PassResult:
        cfg, risk, store = self.cfg, self.cfg.risk, self.store
        now = self.now_ms()

        # 1. read everything first; on failure save nothing
        try:
            markets = self.reader.markets()
            snaps = {l.name: self.reader.account(l.address) for l in cfg.leaders}
            if self.executor is not None:
                self.executor.mark(markets)
                f_equity = self.executor.equity()
            else:
                f_equity = cfg.paper_start_equity
        except Exception as e:
            raise ReadError(short_error(e)) from e

        # 2. freshness
        last_ok = store.meta_get("last_ok_ms")
        fresh = last_ok is None or now - int(last_ok) < risk.max_lag_seconds * 1000
        if not fresh:
            gap = (now - int(last_ok)) / 1000
            self.alerts.send(f"⏸ Bot was out of date for {gap:.0f}s: not chasing opens/adds made meanwhile, "
                             "still following trims and closes")

        # 3. copy model per leader
        states = {}
        all_events: list[CopyEvent] = []
        moves: dict[str, list[Move]] = {}  # coin -> leader moves to report this pass
        for leader in cfg.leaders:
            snap = snaps[leader.name]
            store.record_leader_snapshot(leader.name, snap)
            store.record_equity(now, leader.name, snap.equity)
            state = store.load_copy_state(leader.name)
            if state is None:
                state = init_state(snap.sizes())
                self.alerts.send(fmt_baseline(leader.name, snap.sizes(), cfg.mode))
            else:
                k = compute_k(risk.scale, f_equity, leader.allocation, snap.equity)
                state, events = apply_snapshot(state, snap.sizes(), k, fresh)
                for ev in events:
                    store.record_event(leader.name, ev, now)
                    uncopied = ev.kind in ("trim", "close") and ev.target_before == 0 and ev.target_after == 0
                    if uncopied and self.executor is not None:
                        continue  # trim/close of a position we never copied: changes nothing for us, so no message
                    moves.setdefault(ev.coin, []).append(Move(leader.name, ev, snap.equity))
                all_events.extend(events)
            states[leader.name] = state

        if self.executor is None:
            self._send_moves(moves, {}, markets, None)
            self._save_state(states, now)
            store.record_equity(now, "follower", f_equity)
            return PassResult(fresh=fresh, events=all_events)

        ex = self.executor
        # 4. our own stops
        for coin in sorted(ex.stopped_coins(markets)):
            for name in states:
                states[name] = lock(states[name], coin)
            store.record_risk_event(now, "stop_loss", coin)
            self.alerts.send(f"🛑 Stop loss hit on {coin}: closed. Won't re-enter until the leader closes or flips")

        # Targets and locks don't depend on order results: save them now, so a failure below can be retried
        # safely (no lost stop lock, no stale unwind of a copy that already went out).
        self._save_state(states, now)

        try:
            intents, fills, skips, errors, reduce_only, outcomes, balance = self._reconcile(
                ex, states, markets, set(moves), now)
        except Exception as e:
            failed = {c: Outcome(problem="the order step failed, retrying next pass") for c in moves}
            self._send_moves(moves, failed, markets, None)
            self.alerts.send(f"⚠️ Error placing orders ({trigger}): {short_error(e)}. Retrying next pass")
            raise
        self._send_moves(moves, outcomes, markets, balance)
        return PassResult(fresh=fresh, events=all_events, intents=intents, fills=fills, skips=skips,
                          errors=errors, reduce_only=reduce_only)

    def _send_moves(self, moves: dict[str, list[Move]], outcomes: dict[str, Outcome], markets: dict[str, Market],
                    balance: float | None) -> None:
        risk = self.cfg.risk
        for coin in sorted(moves):
            m = markets.get(coin)
            self.alerts.send(fmt_moves(moves[coin], outcomes.get(coin), m.mid if m else None, self.cfg.mode,
                                       risk.min_order_usd, risk.drift_threshold, balance))

    def _reconcile(self, ex: Executor, states: dict, markets: dict[str, Market], report_coins: set[str], now: int):
        """report_coins: coins with a leader move this pass; their results go in the returned outcomes."""
        cfg, risk, store = self.cfg, self.cfg.risk, self.store
        f_equity = ex.equity()

        # 5. kill switches
        day = datetime.fromtimestamp(now / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
        day_key = f"day_start:{day}"
        day_start = store.meta_get(day_key)
        if day_start is None:
            store.meta_set(day_key, repr(f_equity))
            day_start = repr(f_equity)
        daily_hit = daily_kill_hit(float(day_start), f_equity, risk.daily_loss_kill)
        if daily_hit and store.meta_get(f"kill_alerted:{day}") is None:
            store.meta_set(f"kill_alerted:{day}", "1")
            store.record_risk_event(now, "daily_loss_kill", f"{day_start} -> {f_equity}")
            self.alerts.send(f"🛑 Daily loss limit hit: equity ${float(day_start):,.2f} → ${f_equity:,.2f}. "
                             "Reduce-only until 00:00 UTC.")
        reduce_only = risk.kill_switch or os.path.exists(cfg.kill_file) or daily_hit

        # 6. orders
        targets: dict[str, float] = {}
        for state in states.values():
            for coin, cc in state.items():
                targets[coin] = targets.get(coin, 0.0) + cc.target
        positions = ex.positions()
        current = {c: p.szi for c, p in positions.items()}
        desired, notes = desired_sizes(targets, current, markets, f_equity, risk, reduce_only)
        outcomes = {c: Outcome(before=current.get(c, 0.0)) for c in report_coins}
        for coin, note in notes:
            if coin in outcomes:
                outcomes[coin].notes.append(note)
        lone_fills: list[Fill] = []  # fills with no leader move this pass (rebalances, retries)
        intents, skips = plan_orders(desired, current, markets, risk)
        fills: list[Fill] = []
        errors: list[str] = []
        failed: set[str] = set()
        for intent in intents:
            if intent.coin in failed:
                continue
            m = markets.get(intent.coin)
            try:
                if m is None:
                    raise RuntimeError("no market data")
                if not intent.reduce_only and intent.coin not in self._leverage_set:
                    ex.ensure_leverage(intent.coin, risk.max_leverage)
                    self._leverage_set.add(intent.coin)
                fill = ex.execute(intent, m)
            except Exception as e:  # noqa: BLE001 — one coin's failure must not stop the others
                failed.add(intent.coin)
                msg = f"{intent.coin} {intent.size:+g} failed: {e}"
                errors.append(msg)
                store.record_order(now, cfg.mode, intent.coin, intent.size, None, 0.0, intent.reduce_only,
                                   "error", str(e))
                self._order_problem(outcomes, intent.coin, f"order failed: {e}")
                continue
            if fill is None:
                store.record_order(now, cfg.mode, intent.coin, intent.size, None, 0.0, intent.reduce_only,
                                   "unfilled", None)
                self._order_problem(outcomes, intent.coin, "order not filled yet, retrying each pass")
                continue
            self._order_alerts.pop(intent.coin, None)
            fills.append(fill)
            store.record_order(now, cfg.mode, fill.coin, fill.size, fill.px, fill.fee, intent.reduce_only,
                               "filled", None)
            if fill.coin in outcomes:
                outcomes[fill.coin].fill = fill
            else:
                lone_fills.append(fill)
        for s in skips:
            if s.coin in outcomes:
                outcomes[s.coin].skip = s
                if s.reason != "drift":
                    store.record_skip(now, s.coin, s.reason, s.delta)

        # 7. stops follow our positions
        after = ex.positions()
        stop_jobs = [(c, p, markets.get(c)) for c, p in after.items() if c in markets]
        stop_jobs += [(c, None, markets.get(c)) for c in set(positions) - set(after)]
        for coin, pos, m in stop_jobs:
            try:
                px = None if pos is None else stop_price(pos.szi, pos.entry_px, risk.max_leverage,
                                                         risk.own_stop_loss)
                ex.sync_stop(coin, pos, px, m)
            except Exception as e:  # noqa: BLE001 — orders already went out; finish the pass
                msg = f"{coin} stop update failed: {e}"
                errors.append(msg)
                store.record_risk_event(now, "stop_error", msg)
                self.alerts.send(f"⚠️ Couldn't update the stop on {coin}: {e}")

        balance = ex.equity()
        store.record_equity(now, "follower", balance)
        for fill in lone_fills:
            self.alerts.send(fmt_fill(cfg.mode, fill, current.get(fill.coin, 0.0), balance))
        return intents, fills, skips, errors, reduce_only, outcomes, balance

    def _order_problem(self, outcomes: dict[str, Outcome], coin: str, problem: str) -> None:
        text = f"⚠️ {coin} {problem}"
        if coin in outcomes:  # reported inside the move's message; remember it so retries don't repeat it
            outcomes[coin].problem = problem
            self._order_alerts[coin] = text
        else:
            self._alert_once(coin, text)

    def _alert_once(self, coin: str, text: str) -> None:
        """Repeat order problems are alerted once until the message changes or the coin fills."""
        if self._order_alerts.get(coin) != text:
            self._order_alerts[coin] = text
            self.alerts.send(text)

    def _save_state(self, states: dict, now: int) -> None:
        for name, state in states.items():
            self.store.save_copy_state(name, state)
        self.store.meta_set("last_ok_ms", str(now))
