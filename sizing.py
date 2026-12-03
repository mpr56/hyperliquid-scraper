"""Turn desired positions into orders: drift threshold, $10 minimum, rounding."""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_DOWN, Decimal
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
    reason: Literal["drift", "below_min", "rounds_to_zero"]
    delta: float


def round_size(sz: float, sz_decimals: int) -> float:
    # strip float noise (e.g. -0.0039999999999999 from -149.2 - -69.2) before truncating toward zero
    q = Decimal(1).scaleb(-sz_decimals)
    clean = Decimal(f"{sz:.12g}")
    return float(clean.quantize(q, rounding=ROUND_DOWN))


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
        d = float(desired.get(coin, 0.0))
        c = float(current.get(coin, 0.0))
        m = markets.get(coin)
        if d == 0 and c == 0:
            continue
        if d == 0:
            intents.append(OrderIntent(coin, -c, True, "close"))  # full close: exempt from min/drift
            continue
        delta = d - c
        if abs(delta) <= risk.drift_threshold * abs(d):
            skips.append(Skip(coin, "drift", delta))
            continue
        if m is None:
            continue
        if c != 0 and _sign(d) != _sign(c):
            intents.append(OrderIntent(coin, -c, True, "flip close"))
            c, delta = 0.0, d
        sz = round_size(delta, m.sz_decimals)
        if sz == 0:
            skips.append(Skip(coin, "rounds_to_zero", delta))
            continue
        if abs(sz) * m.mid < risk.min_order_usd:
            skips.append(Skip(coin, "below_min", delta))
            continue
        reduce_only = c != 0 and _sign(sz) != _sign(c)
        intents.append(OrderIntent(coin, sz, reduce_only, "reduce" if reduce_only else ("open" if c == 0 else "add")))
    return intents, skips
