import pytest

from sleeves import Book, pnl, sync, trade_to
from state import Market


def mk(mid):
    return {"BTC": Market("BTC", 5, mid, 2e9, 40, 3e9)}


def test_open_trim_close_realises_pnl():
    b = Book()
    trade_to(b, "BTC", -0.01, 50000)
    assert pnl(b, mk(49000)) == pytest.approx(10.0)
    trade_to(b, "BTC", -0.004, 49000)  # trim 0.006 at a $1,000 gain each
    assert b.realized == pytest.approx(6.0)
    trade_to(b, "BTC", 0.0, 48000)
    assert b.pos == {} and b.realized == pytest.approx(14.0)


def test_add_averages_and_flip_resets_entry():
    b = Book()
    trade_to(b, "BTC", 0.01, 50000)
    trade_to(b, "BTC", 0.02, 52000)
    assert b.pos["BTC"] == [0.02, pytest.approx(51000)]
    trade_to(b, "BTC", -0.01, 50000)
    assert b.realized == pytest.approx(-20.0)
    assert b.pos["BTC"] == [-0.01, 50000]


def test_sync_waits_for_market_data_and_round_trips_json():
    b = Book()
    sync(b, {"BTC": 0.01, "XMR": 3.0}, mk(50000))
    assert set(b.pos) == {"BTC"}
    assert Book.from_json(b.to_json()) == b
