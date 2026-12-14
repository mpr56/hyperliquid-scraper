from copy_model import CoinCopy, CopyEvent
from state import AccountSnapshot, Position
from store import Store


def test_copy_state_roundtrip():
    s = Store(":memory:")
    assert s.load_copy_state("navier") is None
    state = {"BTC": CoinCopy(-69.2, -0.001, False), "ETH": CoinCopy(10, 0, True)}
    s.save_copy_state("navier", state)
    assert s.load_copy_state("navier") == state
    s.save_copy_state("navier", {})
    assert s.load_copy_state("navier") == {}  # seen, but empty — not None


def test_meta_roundtrip():
    s = Store(":memory:")
    assert s.meta_get("x") is None
    s.meta_set("x", "1")
    s.meta_set("x", "2")
    assert s.meta_get("x") == "2"


def test_leader_fill_dedupe():
    s = Store(":memory:")
    fill = {"coin": "BTC", "px": "50000", "sz": "1", "side": "A", "time": 1, "hash": "0xab", "tid": 7}
    s.record_leader_fill("navier", fill)
    s.record_leader_fill("navier", fill)
    assert s.count("leader_fills") == 1


def test_snapshot_and_event_recorded():
    s = Store(":memory:")
    snap = AccountSnapshot("0x1", 100.0, {"BTC": Position("BTC", -1, 50000, 5)}, 10)
    s.record_leader_snapshot("navier", snap)
    s.record_event("navier", CopyEvent("BTC", "open", 0, -1, 0, -0.1), 10)
    assert s.count("leader_positions") == 1
    assert s.count("copy_events") == 1


def test_equity_series_window():
    s = Store(":memory:")
    for t, e in ((100, 1.0), (200, 2.0), (300, 3.0)):
        s.record_equity(t, "follower", e)
    s.record_equity(200, "navier", 9.0)
    assert s.equity_series("follower", 150, 300) == [(200, 2.0), (300, 3.0)]


def test_orders_and_skips_between():
    s = Store(":memory:")
    s.record_order(100, "paper", "BTC", -0.001, 50000, 0.02, False, "filled", None)
    s.record_order(500, "paper", "ETH", 0.01, 3000, 0.01, False, "filled", None)
    s.record_skip(150, "HYPE", "below_min", -0.1)
    orders = s.orders_between(0, 200)
    assert [o["coin"] for o in orders] == ["BTC"]
    assert orders[0]["fee"] == 0.02 and orders[0]["reduce_only"] is False
    skips = s.skips_between(0, 200)
    assert skips == [{"time_ms": 150, "coin": "HYPE", "reason": "below_min", "delta": -0.1}]


def test_claim_mode_refuses_other_mode():
    import pytest

    s = Store(":memory:")
    s.claim_mode("paper")
    s.claim_mode("paper")  # same mode again is fine
    with pytest.raises(ValueError, match="paper"):
        s.claim_mode("live")


def test_old_database_gets_px_column(tmp_path):
    import sqlite3

    from copy_model import CopyEvent

    db = str(tmp_path / "old.db")
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE copy_events (leader TEXT NOT NULL, time_ms INTEGER NOT NULL, coin TEXT, kind TEXT, "
                "leader_prev REAL, leader_now REAL, target_before REAL, target_after REAL)")
    con.commit()
    con.close()
    s = Store(db)
    s.record_event("navier", CopyEvent("BTC", "open", 0.0, -1.0, 0.0, -0.001), 5, 50000.0)
    assert s._query("SELECT px FROM copy_events")[0][0] == 50000.0
