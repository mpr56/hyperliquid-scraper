"""Risk caps applied to copy targets before any order (spec: "Risk")."""
from __future__ import annotations

from dataclasses import dataclass

from config import RiskConfig
from state import Market


@dataclass(frozen=True)
class Note:
    """Why a coin's order was cut or skipped. `code` is short, for the skips table and the daily report."""
    coin: str
    code: str
    text: str


def _sign(x: float) -> int:
    return (x > 0) - (x < 0)


def _usd(x: float) -> str:
    a = abs(x)
    if a >= 1e6:
        return f"${a / 1e6:.0f}M"
    if a >= 1e3:
        return f"${a / 1e3:.0f}k"
    return f"${a:,.0f}"


def restrict_to_reduce(target: float, current: float) -> float:
    """Largest position toward `target` that never grows or flips `current`."""
    if current == 0 or target == 0 or _sign(target) != _sign(current):
        return 0.0
    return _sign(current) * min(abs(target), abs(current))


def increase(target: float, current: float) -> float:
    """Size of the part of a move from `current` to `target` that adds exposure."""
    if current != 0 and target != 0 and _sign(target) != _sign(current):
        return abs(target)  # flip: the whole new side is new exposure
    return max(0.0, abs(target) - abs(current))


def blocked_reason(coin: str, markets: dict[str, Market], risk: RiskConfig, reduce_only_mode: bool,
                   increase_sz: float = 0.0) -> tuple[str, str] | None:
    """(code, text) if this coin may not grow right now, else None.

    `increase_sz` (coin units) is checked against the coin's 24h volume; 0 skips that check.
    """
    m = markets.get(coin)
    if m is None:
        return "no_market", "no market data"
    if coin in risk.coin_blocklist:
        return "blocklist", "it's on your coin blocklist"
    if risk.coin_allowlist and coin not in risk.coin_allowlist:
        return "not_allowlisted", "it isn't on your coin allowlist"
    if m.open_interest_usd < risk.min_open_interest_usd:
        return "thin_market", (f"market too thin ({_usd(m.open_interest_usd)} open interest, "
                               f"minimum {_usd(risk.min_open_interest_usd)})")
    share = risk.max_order_share_of_volume
    if share is not None and increase_sz > 0 and increase_sz * m.mid > share * m.day_volume_usd:
        return "order_too_big", (f"order too big for this market ({_usd(increase_sz * m.mid)} is over "
                                 f"{share:.1%} of its {_usd(m.day_volume_usd)} daily volume)")
    if reduce_only_mode:
        return "reduce_only", "reduce-only mode is on (KILL file, kill switch or daily loss limit)"
    return None


def desired_sizes(
    targets: dict[str, float],
    current: dict[str, float],
    markets: dict[str, Market],
    equity: float,
    risk: RiskConfig,
    reduce_only_mode: bool,
) -> tuple[dict[str, float], list[Note]]:
    desired: dict[str, float] = {}
    notes: list[Note] = []

    for coin in sorted(set(targets) | set(current)):
        t = float(targets.get(coin, 0.0))
        c = float(current.get(coin, 0.0))
        m = markets.get(coin)
        d = t
        blocked = blocked_reason(coin, markets, risk, reduce_only_mode, increase(t, c))
        if blocked is not None:
            d = restrict_to_reduce(t, c)
            if d != t:
                notes.append(Note(coin, *blocked))
        if m is not None and risk.max_position_share is not None and equity > 0:
            cap_sz = risk.max_position_share * equity / m.mid
            if abs(d) > cap_sz:
                d = _sign(d) * cap_sz
                notes.append(Note(coin, "coin_cap",
                                  f"capped at {risk.max_position_share:.0%} of your equity per coin"))
        desired[coin] = d

    # total exposure cap: scale only the increase part of each coin by one factor f
    cap = risk.max_total_exposure * equity
    total = sum(abs(d) * markets[c].mid for c, d in desired.items() if c in markets)
    if total > cap:
        base_total = 0.0
        inc_total = 0.0
        increasing: list[str] = []
        for coin, d in desired.items():
            m = markets.get(coin)
            if m is None:
                continue
            c = float(current.get(coin, 0.0))
            if c != 0 and d != 0 and _sign(d) != _sign(c):  # flip: all of d is new exposure
                inc_total += abs(d) * m.mid
                increasing.append(coin)
            elif abs(d) > abs(c):
                base_total += abs(c) * m.mid
                inc_total += (abs(d) - abs(c)) * m.mid
                increasing.append(coin)
            else:
                base_total += abs(d) * m.mid
        f = 0.0 if inc_total <= 0 else max(0.0, min(1.0, (cap - base_total) / inc_total))
        for coin in increasing:
            c = float(current.get(coin, 0.0))
            d = desired[coin]
            if c != 0 and _sign(d) != _sign(c):
                desired[coin] = f * d
            else:
                desired[coin] = c + f * (d - c)
            notes.append(Note(coin, "total_cap",
                              f"cut to {f:.0%} of the increase by your {risk.max_total_exposure:g}x total exposure cap"))
    return desired, notes


def stop_price(szi: float, entry_px: float, leverage: int, own_stop_loss: float) -> float:
    """Price where the loss equals own_stop_loss x entry margin (margin = notional / leverage)."""
    move = own_stop_loss / leverage
    return entry_px * (1 + move) if szi < 0 else entry_px * (1 - move)


def daily_kill_hit(day_start_equity: float, equity: float, limit: float) -> bool:
    return equity <= day_start_equity * (1 - limit)
