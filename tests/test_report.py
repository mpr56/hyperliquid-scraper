from datetime import date, datetime, timezone

from report import build_report
from store import Store


def ms(h):
    return int(datetime(2026, 12, 4, h, tzinfo=timezone.utc).timestamp() * 1000)


def test_report_numbers():
    s = Store(":memory:")
    s.record_equity(ms(0), "follower", 200.0)
    s.record_equity(ms(23), "follower", 210.0)
    s.record_equity(ms(0), "navier", 4.0e6)
    s.record_equity(ms(23), "navier", 4.2e6)
    s.record_order(ms(5), "paper", "BTC", -0.001, 50000, 0.05, False, "filled", None)
    s.record_order(ms(6), "paper", "ETH", 0.01, 3000, 0.03, False, "filled", None)
    s.record_order(ms(7), "paper", "ETH", 0.01, None, 0.0, False, "error", "boom")
    s.record_skip(ms(8), "HYPE", "below_min", -0.1)
    s.record_equity(ms(23) + 3_600_000 * 2, "follower", 999.0)  # next day: excluded
    text = build_report(s, date(2026, 12, 4), ["navier"], "paper")
    assert "2026-12-04" in text
    assert "+5.00%" in text  # ours: 200 -> 210
    assert "navier" in text and text.count("+5.00%") == 2
    assert "fees $0.08" in text
    assert "2 filled" in text and "1 error" in text
    assert "HYPE" in text and "below_min" in text


def test_report_no_data():
    text = build_report(Store(":memory:"), date(2026, 12, 4), ["navier"], "paper")
    assert "no equity data" in text
