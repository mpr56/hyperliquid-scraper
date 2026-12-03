from datetime import datetime, timezone

from main import seconds_until_next_report


def test_report_schedule():
    assert seconds_until_next_report(datetime(2026, 12, 4, 0, 0, tzinfo=timezone.utc)) == 300
    assert seconds_until_next_report(datetime(2026, 12, 4, 0, 5, tzinfo=timezone.utc)) == 86400
    assert seconds_until_next_report(datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc)) == 3900


def test_poll_delay_is_start_to_start():
    # review I4: a slow pass must not push the next poll past max_lag_seconds
    from main import next_poll_delay

    assert next_poll_delay(started=100.0, now=130.0, interval=60) == 30.0
    assert next_poll_delay(started=100.0, now=175.0, interval=60) == 0.0


def test_build_refuses_db_from_other_mode(tmp_path, monkeypatch):
    # review C3: switching paper -> live on the same db must not replay paper targets into the live account
    from dataclasses import replace

    import pytest

    from config import load_config
    from main import build
    from store import Store

    db = str(tmp_path / "c.db")
    Store(db).claim_mode("paper")
    cfg = replace(load_config("config.yaml"), mode="tracker", db_path=db)
    with pytest.raises(ValueError, match="fresh db_path"):
        build(cfg)
