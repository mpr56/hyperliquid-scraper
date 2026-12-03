from datetime import datetime, timezone

from main import seconds_until_next_report


def test_report_schedule():
    assert seconds_until_next_report(datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)) == 300
    assert seconds_until_next_report(datetime(2026, 12, 4, 0, 5, tzinfo=timezone.utc)) == 86400
    assert seconds_until_next_report(datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc)) == 3900
