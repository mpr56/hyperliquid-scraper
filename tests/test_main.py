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


def test_outage_alerts_after_threshold_and_on_recovery():
    from main import Outage

    sent = []
    o = Outage(sent.append, after_fails=3)
    o.failed(0, "down")
    o.failed(5, "down")
    o.ok("back")  # recovered before the threshold: silent
    assert sent == []
    for t in (10, 15, 25, 45):
        o.failed(t, "down")
    assert sent == ["down"]  # once, on the 3rd consecutive failure
    o.ok("back")
    assert sent == ["down", "back"]

    sent.clear()
    feed = Outage(sent.append, after_seconds=300)
    feed.failed(0, "feed down")
    feed.failed(290, "feed down")
    assert sent == []
    feed.failed(300, "feed down")
    assert sent == ["feed down"]


def test_retry_delay_backs_off_to_poll_interval():
    from main import retry_delay

    assert [retry_delay(n, 60) for n in (1, 2, 3, 4, 5)] == [5, 10, 20, 40, 60]


def test_settle_fills_batches_a_burst():
    import asyncio

    from main import settle_fills

    async def scenario():
        q = asyncio.Queue()
        loop = asyncio.get_running_loop()

        async def burst():  # leader fills 0.05s apart, then silence
            for _ in range(4):
                await asyncio.sleep(0.05)
                q.put_nowait("fill")

        asyncio.create_task(burst())
        start = loop.time()
        n = await settle_fills(q, quiet=0.15, max_wait=2.0, clock=loop.time)
        return n, loop.time() - start

    n, took = asyncio.run(scenario())
    assert n == 4
    assert 0.3 <= took < 1.0  # ~0.2s of fills + 0.15s quiet, well before max_wait


def test_settle_fills_stops_at_max_wait():
    import asyncio

    from main import settle_fills

    async def scenario():
        q = asyncio.Queue()
        loop = asyncio.get_running_loop()

        async def endless():
            while True:
                await asyncio.sleep(0.05)
                q.put_nowait("fill")

        t = asyncio.create_task(endless())
        start = loop.time()
        await settle_fills(q, quiet=0.15, max_wait=0.4, clock=loop.time)
        t.cancel()
        return loop.time() - start

    assert 0.35 <= asyncio.run(scenario()) < 0.6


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
