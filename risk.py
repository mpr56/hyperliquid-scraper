"""Risk caps applied to copy targets before any order (spec: "Risk")."""
from __future__ import annotations

from config import RiskConfig
from state import Market


def _sign(x: float) -> int:
    return (x > 0) - (x < 0)


def restrict_to_reduce(target: float, current: float) -> float:
    """Largest position toward `target` that never grows or flips `current`."""
    if current == 0 or target == 0 or _sign(target) != _sign(current):
        return 0.0
    return _sign(current) * min(abs(target), abs(current))


def desired_sizes(
    targets: dict[str, float],
    current: dict[str, float],
    markets: dict[str, Market],
    equity: float,
    risk: RiskConfig,
    reduce_only_mode: bool,
) -> tuple[dict[str, float], list[tuple[str, str]]]:
    desired: dict[str, float] = {}
    notes: list[tuple[str, str]] = []

    for coin in sorted(set(targets) | set(current)):
        t = float(targets.get(coin, 0.0))
        c = float(current.get(coin, 0.0))
        m = markets.get(coin)
        reason = None
        if m is None:
            reason = "no market data"
        elif coin in risk.coin_blocklist:
            reason = "it's on your coin blocklist"
        elif risk.coin_allowlist and coin not in risk.coin_allowlist:
            reason = "it isn't on your coin allowlist"
        elif m.open_interest_usd < risk.min_open_interest_usd:
            reason = (f"market too thin (${m.open_interest_usd / 1e6:.0f}M open interest, "
                      f"minimum ${risk.min_open_interest_usd / 1e6:.0f}M)")
        elif reduce_only_mode:
            reason = "reduce-only mode is on (KILL file, kill switch or daily loss limit)"
        d = t
        if reason is not None:
            d = restrict_to_reduce(t, c)
            if d != t:
                notes.append((coin, reason))
        if m is not None and risk.max_position_share is not None and equity > 0:
            cap_sz = risk.max_position_share * equity / m.mid
            if abs(d) > cap_sz:
                d = _sign(d) * cap_sz
                notes.append((coin, f"capped at {risk.max_position_share:.0%} of your equity per coin"))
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
            notes.append((coin, f"cut to {f:.0%} of the increase by your {risk.max_total_exposure:g}x total exposure cap"))
    return desired, notes


def stop_price(szi: float, entry_px: float, leverage: int, own_stop_loss: float) -> float:
    """Price where the loss equals own_stop_loss x entry margin (margin = notional / leverage)."""
    move = own_stop_loss / leverage
    return entry_px * (1 + move) if szi < 0 else entry_px * (1 - move)


def daily_kill_hit(day_start_equity: float, equity: float, limit: float) -> bool:
    return equity <= day_start_equity * (1 - limit)
