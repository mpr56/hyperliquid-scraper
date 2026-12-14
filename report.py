"""Daily summary: your PnL, each leader's sleeve against his own PnL, orders, fees and skips.

python report.py [--date YYYY-MM-DD] [--config config.yaml]   (default: yesterday, UTC)

- You: your equity at the start and end of the day.
- Sleeve: a virtual book that holds exactly a leader's copy targets at mid, with no caps, netting, rounding or
  fees (see sleeves.py). Shown in $ and as a share of his slice of your equity at the start of the day.
- His PnL: the change in his all-time PnL over the day, divided by his equity at the start. Unlike equity,
  it isn't moved by deposits or withdrawals.
- *: he still held positions he had before the bot started. They count in his PnL but were never copied.
"""
from __future__ import annotations

import argparse
import json
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone

from store import Store


def _window(day: date) -> tuple[int, int]:
    start = datetime.combine(day, time(0), tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000) - 1


def _span(store: Store, who: str, start: int, end: int) -> tuple[float, float] | None:
    """Value at the start of the day (last point before it, if any) and at the end."""
    series = store.equity_series(who, start, end, with_prior=True)
    return (series[0][1], series[-1][1]) if series else None


def _signed_usd(x: float) -> str:
    return f"{'-' if x < 0 else '+'}${abs(x):,.2f}"


def _held_from_before(store: Store, leader: str, start: int) -> bool:
    """Did he still hold, at the start of the day, a position he had before the bot started watching him?"""
    raw = store.meta_get(f"baseline:{leader}")
    if not raw:
        return False
    return any(not store.ended_before(leader, coin, start) for coin in json.loads(raw))


def build_report(store: Store, day: date, leaders: list[tuple[str, float]], mode: str) -> str:
    """leaders: (name, allocation) pairs."""
    start, end = _window(day)
    lines = [f"Daily report {day.isoformat()} (UTC) · {mode}"]
    you = _span(store, "follower", start, end)
    if you is None:
        lines.append("You: no equity data")
    else:
        a, b = you
        lines.append(f"You: ${a:,.2f} → ${b:,.2f} ({(b - a) / a * 100 if a else 0.0:+.2f}%)")

    starred = False
    for name, alloc in leaders:
        sleeve = _span(store, f"sleeve:{name}", start, end)
        if sleeve is None:
            mine = "no data"
        else:
            gain = sleeve[1] - sleeve[0]
            base = alloc * you[0] if you else 0.0
            mine = _signed_usd(gain) + (f" ({gain / base * 100:+.1f}%)" if base else "")
        pnl, eq = _span(store, f"pnl:{name}", start, end), _span(store, name, start, end)
        if pnl is None or eq is None or eq[0] <= 0:
            his = "his PnL n/a"
        else:
            star = "*" if _held_from_before(store, name, start) else ""
            starred = starred or bool(star)
            his = f"his PnL {(pnl[1] - pnl[0]) / eq[0] * 100:+.1f}%{star}"
        lines.append(f"  {name} sleeve: {mine} · {his}")
    if starred:
        lines.append("  * includes positions held before the bot started")

    orders = store.orders_between(start, end)
    status = Counter(o["status"] for o in orders)
    fees = sum(o["fee"] or 0 for o in orders)
    parts = [f"{status.get('filled', 0)} filled"]
    if status.get("error"):
        parts.append(f"{status['error']} error{'s' if status['error'] > 1 else ''}")
    if status.get("unfilled"):
        parts.append(f"{status['unfilled']} unfilled")
    lines.append(f"Orders: {' · '.join(parts)} · fees ${fees:.2f}")

    skips = Counter((s["coin"], s["reason"]) for s in store.skips_between(start, end))
    lines.append("Skipped: " + (" · ".join(f"{coin} {reason} x{n}" for (coin, reason), n in sorted(skips.items()))
                                or "none"))
    return "\n".join(lines)


def main() -> None:
    from config import load_config

    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--date", help="YYYY-MM-DD (UTC); default yesterday")
    args = ap.parse_args()
    cfg = load_config(args.config)
    day = date.fromisoformat(args.date) if args.date else datetime.now(timezone.utc).date() - timedelta(days=1)
    print(build_report(Store(cfg.db_path), day, [(l.name, l.allocation) for l in cfg.leaders], cfg.mode))


if __name__ == "__main__":
    main()
