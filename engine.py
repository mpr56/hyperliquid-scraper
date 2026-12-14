"""One reconcile pass: snapshot -> copy model -> risk -> sizing -> executor -> store/alerts."""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Callable, Protocol

from alerts import Move, Outcome, fmt_baseline, fmt_fill, fmt_moves, short_error
from config import Config
from copy_model import CopyEvent, apply_snapshot, compute_k, init_state, lock
from executor import Executor, Fill
import sleeves
from risk import blocked_reason, daily_kill_hit, desired_sizes, increase, restrict_to_reduce, stop_price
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

        # 3. kill switches, decided before the copy model so a blocked open is dropped from targets right away
        reduce_only = self._kill_switches(f_equity, now) if self.executor is not None else False

        # 4. copy model per leader
        states = {}
        all_events: list[CopyEvent] = []
        moves: dict[str, list[Move]] = {}  # coin -> leader moves to report this pass
        cuts: list[tuple[str, str, str, float]] = []  # (coin, code, text, dropped size): skipped for good
        for leader in cfg.leaders:
            snap = snaps[leader.name]
            store.record_leader_snapshot(leader.name, snap)
            store.record_equity(now, leader.name, snap.equity)
            if snap.pnl is not None:
                store.record_equity(now, f"pnl:{leader.name}", snap.pnl)
            state = store.load_copy_state(leader.name)
            if state is None:
                state = init_state(snap.sizes())
                store.meta_set(f"baseline:{leader.name}", json.dumps(snap.sizes()))
                self.alerts.send(fmt_baseline(leader.name, snap.sizes(), cfg.mode))
            else:
                k = compute_k(risk.scale, f_equity, leader.allocation, snap.equity)
                state, events = apply_snapshot(state, snap.sizes(), k, fresh)
                if self.executor is not None:
                    state, events = self._drop_blocked(state, events, markets, reduce_only, cuts)
                    if risk.max_leader_exposure is not None:
                        cap_usd = risk.max_leader_exposure * leader.allocation * f_equity
                        state, events = self._cap_leader(leader.name, state, events, markets, cap_usd, cuts)
                for ev in events:
                    m = markets.get(ev.coin)
                    store.record_event(leader.name, ev, now, m.mid if m else None)
                    if self.executor is not None and ev.kind in ("skip_stale", "skip_locked"):
                        store.record_skip(now, ev.coin, "stale" if ev.kind == "skip_stale" else "locked",
                                          k * (ev.leader_now - ev.leader_prev))
                    uncopied = ev.kind in ("trim", "close") and ev.target_before == 0 and ev.target_after == 0
                    if uncopied and self.executor is not None:
                        continue  # trim/close of a position we never copied: changes nothing for us, so no message
                    moves.setdefault(ev.coin, []).append(Move(leader.name, ev, snap.equity))
                all_events.extend(events)
            states[leader.name] = state

        if self.executor is None:
            self._send_moves(moves, {}, markets, None, states)
            self._sync_sleeves(states, markets, now)
            self._save_state(states, now)
            store.record_equity(now, "follower", f_equity)
            return PassResult(fresh=fresh, events=all_events)

        ex = self.executor
        # 5. our own stops
        for coin in sorted(ex.stopped_coins(markets)):
            for name in states:
                states[name] = lock(states[name], coin)
            store.record_risk_event(now, "stop_loss", coin)
            self.alerts.send(f"🛑 Stop loss hit on {coin}: closed. Won't re-enter until the leader closes or flips")

        # Targets and locks don't depend on order results: save them now, so a failure below can be retried
        # safely (no lost stop lock, no stale unwind of a copy that already went out).
        self._sync_sleeves(states, markets, now)
        self._save_state(states, now)

        try:
            intents, fills, skips, errors, outcomes, balance = self._reconcile(
                ex, states, markets, set(moves), now, reduce_only, cuts)
        except Exception as e:
            failed = {c: Outcome(problem="the order step failed, retrying next pass") for c in moves}
            self._send_moves(moves, failed, markets, None, states)
            self.alerts.send(f"⚠️ Error placing orders ({trigger}): {short_error(e)}. Retrying next pass")
            raise
        self._send_moves(moves, outcomes, markets, balance, states)
        return PassResult(fresh=fresh, events=all_events, intents=intents, fills=fills, skips=skips,
                          errors=errors, reduce_only=reduce_only)

    def _send_moves(self, moves: dict[str, list[Move]], outcomes: dict[str, Outcome], markets: dict[str, Market],
                    balance: float | None, states: dict) -> None:
        risk = self.cfg.risk
        for coin in sorted(moves):
            m = markets.get(coin)
            movers = {mv.leader for mv in moves[coin]}
            others = {name: st[coin].target for name, st in states.items()
                      if name not in movers and coin in st and st[coin].target != 0}
            self.alerts.send(fmt_moves(moves[coin], outcomes.get(coin), m.mid if m else None, self.cfg.mode,
                                       risk.min_order_usd, balance, others))

    def _drop_blocked(self, state: dict, events: list[CopyEvent], markets: dict[str, Market], reduce_only: bool,
                      cuts: list[tuple[str, str, str, float]]) -> tuple[dict, list[CopyEvent]]:
        """An open, add or flip we can't copy right now is skipped for good: drop it from the leader's target,
        so it can't pile up and fire later at a worse price once the coin passes the filters again."""
        state = dict(state)
        out = []
        for ev in events:
            inc = increase(ev.target_after, ev.target_before)
            if ev.kind in ("open", "add", "flip") and inc > 0:
                why = blocked_reason(ev.coin, markets, self.cfg.risk, reduce_only, inc)
                if why is not None:
                    keep = 0.0 if ev.kind == "flip" else restrict_to_reduce(ev.target_after, ev.target_before)
                    if ev.coin in state:
                        state[ev.coin] = replace(state[ev.coin], target=keep)
                    cuts.append((ev.coin, *why, ev.target_after - keep))
                    ev = replace(ev, target_after=keep)
            out.append(ev)
        return state, out

    def _cap_leader(self, name: str, state: dict, events: list[CopyEvent], markets: dict[str, Market],
                    cap_usd: float, cuts: list[tuple[str, str, str, float]]) -> tuple[dict, list[CopyEvent]]:
        """Per-leader cap: if this pass's opens/adds take his whole copy past cap_usd, cut them to fit (to zero if
        he was already over). Applied when he trades, never on price, so it doesn't trade back and forth as
        prices move; the cut part is skipped for good, like a blocked open."""
        grew = [ev for ev in events if ev.kind in ("open", "add", "flip") and ev.coin in markets
                and increase(ev.target_after, ev.target_before) > 0]
        if not grew:
            return state, events
        notional = sum(abs(cc.target) * markets[c].mid for c, cc in state.items() if c in markets)
        inc = sum(increase(ev.target_after, ev.target_before) * markets[ev.coin].mid for ev in grew)
        if notional <= cap_usd or inc <= 0:
            return state, events
        g = max(0.0, 1 - (notional - cap_usd) / inc)  # share of this pass's increases that fits
        state = dict(state)
        cut = {}
        for ev in grew:
            before, after = ev.target_before, ev.target_after
            flip = before != 0 and (before > 0) != (after > 0)
            keep = g * after if flip else before + g * (after - before)
            state[ev.coin] = replace(state[ev.coin], target=keep)
            cut[id(ev)] = keep
            cuts.append((ev.coin, "leader_cap", f"{name}'s copy cut to {g:.0%} of this move by your "
                         f"{self.cfg.risk.max_leader_exposure:g}x per-leader cap", after - keep))
        return state, [replace(ev, target_after=cut[id(ev)]) if id(ev) in cut else ev for ev in events]

    def _sync_sleeves(self, states: dict, markets: dict[str, Market], now: int) -> None:
        """Each leader's virtual book follows his copy targets at mid; its PnL feeds the daily report."""
        for name, state in states.items():
            key = f"sleeve:{name}"
            raw = self.store.meta_get(key)
            book = sleeves.Book.from_json(json.loads(raw)) if raw else sleeves.Book()
            sleeves.sync(book, {c: cc.target for c, cc in state.items()}, markets)
            self.store.meta_set(key, json.dumps(book.to_json()))
            self.store.record_equity(now, key, sleeves.pnl(book, markets))

    def _kill_switches(self, f_equity: float, now: int) -> bool:
        """True if only reductions are allowed this pass (KILL file, kill switch or daily loss limit)."""
        cfg, risk, store = self.cfg, self.cfg.risk, self.store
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
        return bool(risk.kill_switch or os.path.exists(cfg.kill_file) or daily_hit)

    def _reconcile(self, ex: Executor, states: dict, markets: dict[str, Market], report_coins: set[str], now: int,
                   reduce_only: bool, cuts: list[tuple[str, str, str, float]]):
        """report_coins: coins with a leader move this pass; their results go in the returned outcomes.
        cuts: increases the copy model step dropped for good (blocked coins, per-leader cap)."""
        cfg, risk, store = self.cfg, self.cfg.risk, self.store
        f_equity = ex.equity()

        # 6. orders
        targets: dict[str, float] = {}
        for state in states.values():
            for coin, cc in state.items():
                targets[coin] = targets.get(coin, 0.0) + cc.target
        cuts = list(cuts)
        positions = ex.positions()
        current = {c: p.szi for c, p in positions.items()}
        desired, notes = desired_sizes(targets, current, markets, f_equity, risk, reduce_only)
        cuts += [(n.coin, n.code, n.text, desired.get(n.coin, 0.0) - targets.get(n.coin, 0.0)) for n in notes]
        outcomes = {c: Outcome(before=current.get(c, 0.0)) for c in report_coins}
        for coin, code, text, size in cuts:
            if coin in outcomes:  # only coins a leader moved this pass, so a standing cap isn't logged every pass
                outcomes[coin].notes.append(text)
                store.record_skip(now, coin, code, size)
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
        return intents, fills, skips, errors, outcomes, balance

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
