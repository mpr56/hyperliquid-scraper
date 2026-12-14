import json
from datetime import date, datetime, timezone

from copy_model import CopyEvent
from report import build_report
from store import Store


def ms(h, day=4):
    return int(datetime(2026, 12, day, h, tzinfo=timezone.utc).timestamp() * 1000)


def test_report_layout():
    s = Store(":memory:")
    s.record_equity(ms(0), "follower", 991.06)
    s.record_equity(ms(23), "follower", 1029.11)
    s.record_equity(ms(0), "sleeve:navier", 5.0)
    s.record_equity(ms(23), "sleeve:navier", 36.2)
    s.record_equity(ms(0), "navier", 4.0e6)
    s.record_equity(ms(0), "pnl:navier", 1.0e6)
    s.record_equity(ms(23), "pnl:navier", 1.0e6 + 916_000)
    s.meta_set("baseline:navier", json.dumps({"BTC": -108.0}))
    s.record_order(ms(5), "paper", "BTC", -0.001, 50000, 0.05, False, "filled", None)
    s.record_order(ms(6), "paper", "ETH", 0.01, 3000, 0.03, False, "filled", None)
    s.record_order(ms(7), "paper", "ETH", 0.01, None, 0.0, False, "error", "boom")
    s.record_skip(ms(8), "XMR", "thin_market", 1.0)
    s.record_skip(ms(9), "ZEC", "rounds_to_zero", 0.0001)
    s.record_equity(ms(2, day=5), "follower", 999.0)  # next day: excluded
    text = build_report(s, date(2026, 12, 4), [("navier", 0.5), ("ferall", 0.5)], "paper")
    assert text.splitlines() == [
        "Daily report 2026-12-04 (UTC) · paper",
        "You: $991.06 → $1,029.11 (+3.84%)",
        "  navier sleeve: +$31.20 (+6.3%) · his PnL +22.9%*",
        "  ferall sleeve: no data · his PnL n/a",
        "  * includes positions held before the bot started",
        "Orders: 2 filled · 1 error · fees $0.08",
        "Skipped: XMR thin_market x1 · ZEC rounds_to_zero x1",
    ]


def test_deposit_is_not_a_gain():
    # review test 5: ferall deposits 100K mid-day; his equity goes +40% but his PnL only +2.9%
    s = Store(":memory:")
    s.record_equity(ms(0), "ferall", 250_000.0)
    s.record_equity(ms(12), "ferall", 357_250.0)
    s.record_equity(ms(0), "pnl:ferall", 1000.0)
    s.record_equity(ms(23), "pnl:ferall", 8250.0)
    text = build_report(s, date(2026, 12, 4), [("ferall", 1.0)], "paper")
    assert "his PnL +2.9%" in text and "40" not in text


def test_day_starts_from_the_last_value_before_midnight():
    s = Store(":memory:")
    s.record_equity(ms(23, day=3), "follower", 1000.0)
    s.record_equity(ms(12), "follower", 1010.0)
    assert "You: $1,000.00 → $1,010.00 (+1.00%)" in build_report(s, date(2026, 12, 4), [], "paper")


def test_footnote_dropped_once_old_position_closed():
    s = Store(":memory:")
    s.meta_set("baseline:navier", json.dumps({"BTC": -108.0}))
    s.record_event("navier", CopyEvent("BTC", "close", -108.0, 0.0, 0.0, 0.0), ms(10, day=3), 50000.0)
    s.record_equity(ms(0), "navier", 4.0e6)
    s.record_equity(ms(0), "pnl:navier", 0.0)
    s.record_equity(ms(23), "pnl:navier", 40_000.0)
    text = build_report(s, date(2026, 12, 4), [("navier", 0.5)], "paper")
    assert "his PnL +1.0%" in text and "*" not in text


def test_report_no_data():
    text = build_report(Store(":memory:"), date(2026, 12, 4), [("navier", 1.0)], "paper")
    assert "You: no equity data" in text and "Skipped: none" in text
