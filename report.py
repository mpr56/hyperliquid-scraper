"""Daily summary: our PnL after fees vs each leader's equity change, fees, skips.

python report.py [--date YYYY-MM-DD] [--config config.yaml]   (default: yesterday, UTC)
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone

from store import Store


def _window(day: date) -> tuple[int, int]:
    start = datetime.combine(day, time(0), tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000) - 1


def _change(series: list[tuple[int, float]]) -> str:
    if len(series) < 1:
        return "no equity data"
    a, b = series[0][1], series[-1][1]
    pct = (b - a) / a * 100 if a else 0.0
    return f"${a:,.2f} -> ${b:,.2f} ({pct:+.2f}%)"


def build_report(store: Store, day: date, leader_names: list[str], mode: str) -> str:
    start, end = _window(day)
    lines = [f"Daily report {day.isoformat()} (UTC) - mode {mode}"]
    lines.append(f"You: {_change(store.equity_series('follower', start, end))}")
    for name in leader_names:
        lines.append(f"{name}: {_change(store.equity_series(name, start, end))}")
    orders = store.orders_between(start, end)
    status = Counter(o["status"] for o in orders)
    fees = sum(o["fee"] or 0 for o in orders)
    parts = [f"{status.get('filled', 0)} filled"]
    if status.get("error"):
        parts.append(f"{status['error']} error{'s' if status['error'] > 1 else ''}")
    if status.get("unfilled"):
        parts.append(f"{status['unfilled']} unfilled")
    lines.append(f"Orders: {', '.join(parts)}; fees ${fees:.2f}")
    skips = store.skips_between(start, end)
    if skips:
        lines.append("Skipped:")
        for (coin, reason), n in sorted(Counter((s["coin"], s["reason"]) for s in skips).items()):
            lines.append(f"  {coin} {reason} x{n}")
    else:
        lines.append("Skipped: none")
    return "\n".join(lines)


def main() -> None:
    from config import load_config

    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--date", help="YYYY-MM-DD (UTC); default yesterday")
    args = ap.parse_args()
    cfg = load_config(args.config)
    day = date.fromisoformat(args.date) if args.date else datetime.now(timezone.utc).date() - timedelta(days=1)
    print(build_report(Store(cfg.db_path), day, [l.name for l in cfg.leaders], cfg.mode))


if __name__ == "__main__":
    main()
