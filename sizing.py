"""Turn desired positions into orders: snap to the size grid, $10 minimum."""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal
from typing import Literal

from config import RiskConfig
from state import Market


@dataclass(frozen=True)
class OrderIntent:
    coin: str
    size: float  # signed delta in coin units (+ buy, - sell)
    reduce_only: bool
    reason: str


@dataclass(frozen=True)
class Skip:
    coin: str
    reason: Literal["below_min", "rounds_to_zero"]
    delta: float


def _clean(sz: float) -> Decimal:
    # strip float noise (e.g. -0.0039999999999999 from -149.2 - -69.2) before rounding
    return Decimal(f"{sz:.12g}")


def round_size(sz: float, sz_decimals: int) -> float:
    """Truncate toward zero (used for order remainders, which must never exceed what is left)."""
    return float(_clean(sz).quantize(Decimal(1).scaleb(-sz_decimals), rounding=ROUND_DOWN))


def snap(sz: float, sz_decimals: int) -> float:
    """Nearest point on the size grid. Used for targets, so open + close of the same copy cancel exactly."""
    return float(_clean(sz).quantize(Decimal(1).scaleb(-sz_decimals), rounding=ROUND_HALF_EVEN))


def round_price(px: float, sz_decimals: int) -> float:
    if px == 0:
        return 0.0
    sig = 5 - int(math.floor(math.log10(abs(px)))) - 1
    px = round(px, sig)
    return round(px, max(0, 6 - sz_decimals))


def _sign(x: float) -> int:
    return (x > 0) - (x < 0)


def plan_orders(
    desired: dict[str, float],
    current: dict[str, float],
    markets: dict[str, Market],
    risk: RiskConfig,
) -> tuple[list[OrderIntent], list[Skip]]:
    intents: list[OrderIntent] = []
    skips: list[Skip] = []
    for coin in sorted(set(desired) | set(current)):
        raw = float(desired.get(coin, 0.0))
        c = float(current.get(coin, 0.0))
        m = markets.get(coin)
        if raw == 0 and c == 0:
            continue
        if raw == 0:
            intents.append(OrderIntent(coin, -c, True, "close"))  # full close: exempt from the minimum
            continue
        if m is None:
            continue
        # Snap the target, not the order: our position is always on the grid, so the difference is too,
        # and closing a copy later trades back exactly what opening it bought (no crumbs left behind).
        d = snap(raw, m.sz_decimals)
        if d == 0:
            if c != 0:
                intents.append(OrderIntent(coin, -c, True, "close"))
            else:
                skips.append(Skip(coin, "rounds_to_zero", raw))
            continue
        if c != 0 and _sign(d) != _sign(c):
            intents.append(OrderIntent(coin, -c, True, "flip close"))
            c = 0.0
        sz = snap(d - c, m.sz_decimals)  # both on the grid; snapping again only strips float noise
        if sz == 0:
            continue
        if abs(sz) * m.mid < risk.min_order_usd:
            skips.append(Skip(coin, "below_min", sz))
            continue
        reduce_only = c != 0 and _sign(sz) != _sign(c)
        intents.append(OrderIntent(coin, sz, reduce_only, "reduce" if reduce_only else ("open" if c == 0 else "add")))
    return intents, skips
