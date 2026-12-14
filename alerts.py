"""Telegram alerts (best effort: never raises)."""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Callable

import requests

from copy_model import CopyEvent
from executor import Fill
from sizing import Skip

log = logging.getLogger("copybot.alerts")
_MAX = 4000


class Alerts:
    def __init__(self, token: str | None, chat_id: str | None, post: Callable = requests.post,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        self.token = token
        self.chat_id = chat_id
        self.post = post
        self.sleep = sleep

    def send(self, text: str) -> None:
        log.info("alert: %s", text)
        if not self.token or not self.chat_id:
            return
        if len(text) > _MAX:
            text = text[: _MAX - 3] + "..."
        for attempt in (1, 2):
            try:
                r = self.post(
                    f"https://api.telegram.org/bot{self.token}/sendMessage",
                    json={"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True},
                    timeout=5,
                )
                if getattr(r, "status_code", 200) != 200:
                    log.warning("telegram returned %s: %s", r.status_code, getattr(r, "text", ""))
                return
            except Exception as e:  # noqa: BLE001 — alerts must never break trading
                # the request URL contains the bot token: keep it out of the logs
                log.warning("telegram send failed (attempt %d): %s", attempt, str(e).replace(self.token, "<token>"))
                if attempt == 1:
                    self.sleep(2)


def short_error(e: BaseException) -> str:
    """'HTTP 502 Bad Gateway' instead of a whole nginx error page."""
    status = getattr(e, "status_code", None)
    if status is not None:
        detail = getattr(e, "error_message", None) or getattr(e, "message", None) or ""
        title = re.search(r"<title>(.*?)</title>", str(detail), re.I | re.S)
        detail = title.group(1) if title else re.sub(r"<[^>]+>|\s+", " ", str(detail)).strip()
        detail = detail.removeprefix(str(status)).strip()
        return f"HTTP {status} {detail[:120]}".strip()
    text = re.sub(r"\s+", " ", str(e)).strip()
    return f"{type(e).__name__}: {text[:150]}" if text else type(e).__name__


# --- message formatting ---------------------------------------------------------------------------
# One Telegram message per coin per pass: what the leader did, what his copy became, what we traded.
#   🟢 the leader added exposure   🔴 he reduced it   ⚪ we traded nothing for it


@dataclass(frozen=True)
class Move:
    leader: str
    event: CopyEvent
    leader_equity: float


@dataclass
class Outcome:
    """What our side did for one coin in one pass."""
    before: float = 0.0  # our size before this pass's order
    fill: Fill | None = None
    skip: Skip | None = None
    notes: list[str] = field(default_factory=list)
    problem: str | None = None  # order error / not filled


def side(sz: float) -> str:
    return "long" if sz > 0 else "short" if sz < 0 else "flat"


def num(x: float) -> str:
    """Coin amounts: 2.006, 41.75, 117,602, 2.10M."""
    a = abs(x)
    if a >= 999_995:
        return f"{x / 1e6:.2f}M"
    if a >= 1000:
        return f"{x:,.0f}"
    return f"{x:.4g}"


def price(p: float) -> str:
    if p >= 1000:
        return f"${p:,.0f}"
    if p >= 1:
        return f"${p:,.2f}"
    return f"${p:.4g}"


def usd(x: float) -> str:
    a = abs(x)
    if a >= 999_500:
        return f"${a / 1e6:.1f}M"
    if a >= 9_999.995:
        return f"${a / 1e3:.0f}k"
    return f"${a:,.2f}"


def usd_short(x: float) -> str:
    """Leader-side amounts, where cents are noise: $48k, $6.6k, $950."""
    a = abs(x)
    if a >= 999_500:
        return f"${a / 1e6:.1f}M"
    if a >= 9_950:
        return f"${a / 1e3:.0f}k"
    if a >= 999.5:
        return f"${a / 1e3:.1f}k"
    return f"${a:,.0f}"


def pct(x: float) -> str:
    return f"{x:.0%}" if x >= 0.01 else "<1%"


def _leader_grew(ev: CopyEvent) -> bool:
    prev, now = ev.leader_prev, ev.leader_now
    return now != 0 and (prev == 0 or (prev > 0) != (now > 0) or abs(now) > abs(prev))


def _flipped(a: float, b: float) -> bool:
    return a != 0 and b != 0 and (a > 0) != (b > 0)


def _held(sz: float) -> str:
    return f"{side(sz)} {num(abs(sz))}" if sz else "flat"


def _headline(ev: CopyEvent) -> str:
    prev, now, c = ev.leader_prev, ev.leader_now, ev.coin
    if prev == 0:
        return f"opened {c} {side(now)}"
    if now == 0:
        return f"closed {c} {side(prev)}"
    if (prev > 0) != (now > 0):
        return f"flipped {c} {side(prev)} → {side(now)}"
    if abs(now) > abs(prev):
        return f"added to {c} {side(now)}"
    return f"trimmed {c} {side(now)} by {pct(1 - abs(now) / abs(prev))}"


def _him(m: Move, mid: float | None) -> str:
    ev = m.event
    prev, now, c = ev.leader_prev, ev.leader_now, ev.coin
    if _flipped(prev, now):
        line = f"Him: {side(prev)} {num(abs(prev))} → {side(now)} {num(abs(now))} {c}"
        added = abs(now)
    else:
        left = num(abs(prev)) if prev else "flat"
        line = f"Him: {left} {c} → flat" if now == 0 else f"Him: {left} → {num(abs(now))} {c}"
        added = abs(now) - abs(prev) if _leader_grew(ev) else 0.0
    if added > 0 and mid:
        share = f", {pct(added * mid / m.leader_equity)} of his account" if m.leader_equity > 0 else ""
        line += f" (+{usd_short(added * mid)}{share})"
    return line


def _his_copy(ev: CopyEvent) -> str | None:
    """How this move changed his copy target (before netting with other leaders and before caps)."""
    before, after, c = ev.target_before, ev.target_after, ev.coin
    if after == before:
        return None
    if _flipped(before, after):
        return f"His copy: {_held(before)} → {_held(after)} {c}"
    delta = after - before
    signed = ("+" if delta > 0 else "") + num(delta)
    return f"His copy: {signed} {c}, closed" if after == 0 else f"His copy: {signed} {c} {side(after)}"


def _you(o: Outcome | None, kind: str, coin: str, mid: float | None, min_order_usd: float) -> str:
    if o is not None and o.fill is not None:
        f = o.fill
        verb = "bought" if f.size > 0 else "sold"
        line = f"You: {verb} {num(abs(f.size))} {coin} @ {price(f.px)} = {usd(abs(f.size) * f.px)}"
        return line + "".join(f"\nNote: {n}" for n in o.notes)
    if o is not None and o.problem:
        return f"You: ⚠️ {o.problem}"
    if kind == "skip_stale":
        return "You: skipped, the bot was out of date when this happened (it doesn't chase old opens and adds)"
    if kind == "skip_locked":
        return f"You: skipped, {coin} is locked after your stop loss until he closes or flips"
    if o is not None and o.notes:
        return f"You: skipped, {o.notes[0]}"
    if o is not None and o.skip is not None:
        s = o.skip
        if s.reason == "below_min":
            amount = f"would be {usd(abs(s.delta) * mid)}" if mid else "is"
            return f"You: skipped, the order {amount} (minimum ${min_order_usd:g})"
        return "You: skipped, the order is too small to place"
    return "You: no trade needed"


def _net(coin: str, o: Outcome | None, moves: list[Move], others: dict[str, float]) -> str:
    """Our whole position in the coin, and how this move sits against the other leaders holding it."""
    before = o.before if o is not None else 0.0
    after = before + (o.fill.size if o is not None and o.fill is not None else 0.0)
    ev = moves[-1].event
    direction = ev.leader_now - ev.leader_prev
    rel = ", ".join(f"{'offsets' if (direction > 0) != (t > 0) else 'adds to'} {name}"
                    for name, t in sorted(others.items()))
    change = f"{_held(before)} → {_held(after)}" if after != before else f"{_held(before)}, unchanged"
    return f"Net {coin}: {change} ({rel})"


def fmt_moves(moves: list[Move], outcome: Outcome | None, mid: float | None, mode: str,
              min_order_usd: float = 10, balance: float | None = None,
              others: dict[str, float] | None = None) -> str:
    """One message for one coin: every leader move on it this pass, then what we did (not in tracker mode).

    others: copy targets of leaders who hold this coin but didn't move it this pass (for the Net line).
    """
    coin = moves[0].event.coin
    copied = mode == "tracker" or (outcome is not None and outcome.fill is not None)
    dot = ("🟢" if _leader_grew(moves[0].event) else "🔴") if copied else "⚪"
    lines = []
    for i, m in enumerate(moves):
        head = f"{m.leader} {_headline(m.event)}"
        if i == 0:
            head = f"{dot} {head}" + (" (not copied)" if not copied else "")
        lines += [head, _him(m, mid)]
        if mode != "tracker" and (copy := _his_copy(m.event)):
            lines.append(copy)
    if mode != "tracker":
        lines.append(_you(outcome, moves[-1].event.kind, coin, mid, min_order_usd))
        others = {n: t for n, t in (others or {}).items() if t}
        if others:
            lines.append(_net(coin, outcome, moves, others))
        if outcome is not None and outcome.fill is not None and balance is not None:
            lines.append(f"{'Paper balance' if mode == 'paper' else 'Balance'}: {usd(balance)}")
    return "\n".join(lines)


def fmt_fill(mode: str, f: Fill, before: float, balance: float | None) -> str:
    """A fill with no leader move behind it this pass (rebalance or a retried order)."""
    o = Outcome(before=before, fill=f)
    you = _you(o, "", f.coin, f.px, 0).removeprefix("You: ")
    text = f"🔁 {f.coin} rebalanced: {you}"
    if balance is not None:
        text += f"\n{'Paper balance' if mode == 'paper' else 'Balance'}: {usd(balance)}"
    return text


def fmt_started(mode: str, network: str, leaders: list[tuple[str, float]], equity: float | None) -> str:
    if mode == "tracker":
        what = "tracker: alerts only, no trading"
    else:
        what = ("paper" if mode == "paper" else "LIVE") + (f", {usd(equity)}" if equity is not None else "")
    if network != "mainnet":
        what += f", {network}"
    follow = ", ".join(f"{n} {a:.0%}" for n, a in leaders) if mode != "tracker" else ", ".join(n for n, _ in leaders)
    return f"▶️ Copybot started ({what})\n{'Following' if mode != 'tracker' else 'Watching'}: {follow}"


def fmt_baseline(leader: str, sizes: dict[str, float], mode: str) -> str:
    verb = "reported" if mode == "tracker" else "copied"
    if not sizes:
        return f"👀 Watching {leader}: no open positions right now\nEvery move from now on gets {verb}."
    items = [f"{c} {side(s)} {num(abs(s))}" for c, s in sorted(sizes.items())]
    rows = [" · ".join(items[i:i + 3]) for i in range(0, len(items), 3)]
    n = len(items)
    return (f"👀 Watching {leader}: ignoring his {n} current position{'s' if n != 1 else ''}\n"
            + "\n".join(rows) + f"\nOnly his moves from now on get {verb}.")
