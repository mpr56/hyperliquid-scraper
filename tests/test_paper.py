import pytest

from paper import PaperExecutor
from sizing import OrderIntent
from state import Market
from store import Store

FEE = 0.00045


def btc(mid):
    return Market("BTC", 5, mid, 2e9, 40, 3e9)


def test_open_and_equity():
    px = PaperExecutor(Store(":memory:"), 200)
    f = px.execute(OrderIntent("BTC", -0.003, False, "open"), btc(53000))
    assert f.size == -0.003 and f.px == 53000
    assert f.fee == pytest.approx(0.003 * 53000 * FEE)
    assert px.equity() == pytest.approx(200 - f.fee)
    px.mark({"BTC": btc(52000)})
    assert px.equity() == pytest.approx(200 - f.fee + 3.0)
    pos = px.positions()["BTC"]
    assert pos.szi == -0.003 and pos.entry_px == 53000 and pos.unrealized_pnl == pytest.approx(3.0)


def test_reduce_realises_pnl():
    px = PaperExecutor(Store(":memory:"), 200)
    f1 = px.execute(OrderIntent("BTC", -0.003, False, "open"), btc(53000))
    f2 = px.execute(OrderIntent("BTC", 0.001, True, "reduce"), btc(52000))
    px.mark({"BTC": btc(52000)})
    pos = px.positions()["BTC"]
    assert pos.szi == pytest.approx(-0.002) and pos.entry_px == 53000
    # cash = 200 - fees + realised 1.0; equity adds uPnL 2.0
    assert px.equity() == pytest.approx(200 - f1.fee - f2.fee + 1.0 + 2.0)


def test_add_averages_entry():
    px = PaperExecutor(Store(":memory:"), 200)
    px.execute(OrderIntent("BTC", 0.001, False, "open"), btc(50000))
    px.execute(OrderIntent("BTC", 0.001, False, "add"), btc(52000))
    assert px.positions()["BTC"].entry_px == pytest.approx(51000)


def test_close_removes_position():
    px = PaperExecutor(Store(":memory:"), 200)
    px.execute(OrderIntent("BTC", 0.001, False, "open"), btc(50000))
    px.execute(OrderIntent("BTC", -0.001, True, "close"), btc(50000))
    assert px.positions() == {}


def test_stop_triggers_and_closes():
    px = PaperExecutor(Store(":memory:"), 200)
    f = px.execute(OrderIntent("BTC", -0.003, False, "open"), btc(60000))
    px.sync_stop("BTC", px.positions()["BTC"], 65000, btc(60000))
    px.mark({"BTC": btc(64000)})
    assert px.stopped_coins({"BTC": btc(64000)}) == set()
    px.mark({"BTC": btc(65100)})
    assert px.stopped_coins({"BTC": btc(65100)}) == {"BTC"}
    assert px.positions() == {}
    stop_fee = 0.003 * 65000 * FEE
    assert px.equity() == pytest.approx(200 - f.fee - 0.003 * 5000 - stop_fee)
    assert px.stopped_coins({"BTC": btc(70000)}) == set()  # stop removed


def test_sync_stop_none_clears():
    px = PaperExecutor(Store(":memory:"), 200)
    px.execute(OrderIntent("BTC", -0.003, False, "open"), btc(60000))
    px.sync_stop("BTC", px.positions()["BTC"], 65000, btc(60000))
    px.sync_stop("BTC", None, None, btc(60000))
    assert px.stopped_coins({"BTC": btc(70000)}) == set()


def test_ledger_persists():
    store = Store(":memory:")
    px = PaperExecutor(store, 200)
    px.execute(OrderIntent("BTC", -0.003, False, "open"), btc(53000))
    eq = px.equity()
    px2 = PaperExecutor(store, 999)
    assert px2.positions()["BTC"].szi == -0.003
    assert px2.equity() == pytest.approx(eq)


def test_slippage_buys_above_and_sells_below_mid():
    bps = {"BTC": 3.0}
    px = PaperExecutor(Store(":memory:"), 1000, slippage_bps=lambda c: bps.get(c, 15.0))
    buy = px.execute(OrderIntent("BTC", 0.002, False, "open"), btc(50000))
    assert buy.px == pytest.approx(50015)
    sell = px.execute(OrderIntent("BTC", -0.002, True, "close"), btc(50000))
    assert sell.px == pytest.approx(49985)
    assert px.positions() == {}
    assert px.equity() == pytest.approx(1000 - 0.002 * 30 - buy.fee - sell.fee)
    xmr = px.execute(OrderIntent("XMR", -1.0, False, "open"), Market("XMR", 2, 400.0, 5e7, 10, 1e8))
    assert xmr.px == pytest.approx(399.4)


def test_config_slippage_reaches_paper(risk):
    px = PaperExecutor(Store(":memory:"), 1000, slippage_bps=risk.slippage_bps)
    assert px.execute(OrderIntent("ETH", 0.01, False, "open"), Market("ETH", 4, 3000.0, 1e9, 25, 2e9)).px == \
        pytest.approx(3000.9)
