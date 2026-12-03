"""Percentage-mirroring copy model (see spec: "The copy model").

Pure functions over per-coin state for one leader:
  open/add  -> target += k * (now - prev)        (only when the snapshot is fresh)
  trim      -> target *= now / prev
  close     -> target = 0, unlock
  flip      -> close, then open of `now` (open part only when fresh)
  locked    -> adds/opens ignored until the leader closes or flips
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Literal

EventKind = Literal["open", "add", "trim", "close", "flip", "skip_stale", "skip_locked"]


@dataclass
class CoinCopy:
    leader_prev: float = 0.0
    target: float = 0.0
    locked: bool = False


@dataclass(frozen=True)
class CopyEvent:
    coin: str
    kind: EventKind
    leader_prev: float
    leader_now: float
    target_before: float
    target_after: float


def _same(a: float, b: float) -> bool:
    return math.isclose(a, b, rel_tol=1e-12, abs_tol=1e-12)


def init_state(leader_sizes: dict[str, float]) -> dict[str, CoinCopy]:
    return {c: CoinCopy(leader_prev=s) for c, s in leader_sizes.items() if s != 0}


def compute_k(scale: float, follower_equity: float, allocation: float, leader_equity: float) -> float:
    if leader_equity <= 0:
        return 0.0
    return scale * follower_equity * allocation / leader_equity


def _step(c: CoinCopy, now: float, k: float, fresh: bool) -> tuple[CoinCopy, EventKind | None]:
    prev = c.leader_prev
    if _same(now, prev):
        return replace(c, leader_prev=now), None
    if _same(now, 0.0):
        return CoinCopy(leader_prev=0.0, target=0.0, locked=False), "close"
    if not _same(prev, 0.0) and (prev > 0) != (now > 0):
        # flip: close, then open of `now`
        target = k * now if fresh else 0.0
        return CoinCopy(leader_prev=now, target=target, locked=False), "flip"
    if not _same(prev, 0.0) and abs(now) < abs(prev):
        return replace(c, leader_prev=now, target=c.target * now / prev), "trim"
    # open (prev == 0) or add (same sign, larger)
    kind: EventKind = "open" if _same(prev, 0.0) else "add"
    if c.locked:
        return replace(c, leader_prev=now), "skip_locked"
    if not fresh:
        return replace(c, leader_prev=now), "skip_stale"
    return replace(c, leader_prev=now, target=c.target + k * (now - prev)), kind


def apply_snapshot(
    state: dict[str, CoinCopy], leader_sizes: dict[str, float], k: float, fresh: bool
) -> tuple[dict[str, CoinCopy], list[CopyEvent]]:
    new: dict[str, CoinCopy] = {}
    events: list[CopyEvent] = []
    for coin in sorted(set(state) | set(leader_sizes)):
        cur = state.get(coin, CoinCopy())
        now = float(leader_sizes.get(coin, 0.0))
        nxt, kind = _step(cur, now, k, fresh)
        if kind is not None:
            events.append(CopyEvent(coin, kind, cur.leader_prev, now, cur.target, nxt.target))
        if _same(nxt.leader_prev, 0.0) and _same(nxt.target, 0.0) and not nxt.locked:
            continue
        new[coin] = nxt
    return new, events


def lock(state: dict[str, CoinCopy], coin: str) -> dict[str, CoinCopy]:
    """Our stop fired: copy nothing on this coin until the leader closes or flips.

    No-op when the leader holds nothing in the coin (nothing to wait for).
    """
    new = {c: replace(v) for c, v in state.items()}
    cur = new.get(coin)
    if cur is None or _same(cur.leader_prev, 0.0):
        return new
    new[coin] = CoinCopy(leader_prev=cur.leader_prev, target=0.0, locked=True)
    return new
