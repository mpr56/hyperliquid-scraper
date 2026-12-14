import pytest

from executor import LiveExecutor
from sizing import OrderIntent
from state import AccountSnapshot, Market, Position

ACCT = "0x" + "a" * 40
ETH = Market("ETH", 4, 3000.0, 1e9, 25, 2e9)


def ok(status):
    return {"status": "ok", "response": {"type": "order", "data": {"statuses": [status]}}}


class FakeExchange:
    def __init__(self, responses):
        self.responses = list(responses)
        self.orders = []
        self.cancels = []
        self.leverage = []

    def order(self, name, is_buy, sz, limit_px, order_type, reduce_only=False):
        self.orders.append(dict(name=name, is_buy=is_buy, sz=sz, px=limit_px, type=order_type, ro=reduce_only))
        return self.responses.pop(0)

    def cancel(self, name, oid):
        self.cancels.append((name, oid))
        return {"status": "ok", "response": {"type": "cancel", "data": {"statuses": ["success"]}}}

    def update_leverage(self, leverage, name, is_cross=True):
        self.leverage.append((leverage, name, is_cross))
        return {"status": "ok", "response": {"type": "default"}}


class FakeInfo:
    def __init__(self, fills=(), order_statuses=(), open_orders=()):
        self.fills = list(fills)
        self.order_statuses = list(order_statuses)
        self.open_orders = list(open_orders)

    def user_fills_by_time(self, user, start, end=None):
        return [f for f in self.fills if f["time"] >= start]

    def query_order_by_oid(self, user, oid):
        st = self.order_statuses.pop(0) if self.order_statuses else "open"
        return {"status": "order", "order": {"status": st}}

    def frontend_open_orders(self, user, dex=""):
        return self.open_orders


class FakeReader:
    def account(self, address):
        return AccountSnapshot(address, 500.0, {"ETH": Position("ETH", 0.02, 3000, 1.0)}, 0)

    def best_bid_ask(self, coin):
        return 2999.9, 3000.1


def fill(oid, sz, px, side="B", t=1_000_000, fee=0.01):
    return {"coin": "ETH", "oid": oid, "sz": str(sz), "px": str(px), "side": side, "time": t, "fee": str(fee)}


def make(responses, info, clock=None, store=None):
    clock = clock or {"t": 1_000_000}
    ex = FakeExchange(responses)

    def now():
        return clock["t"]

    def sleep(s):
        clock["t"] += int(s * 1000)

    return LiveExecutor(ex, info, FakeReader(), ACCT, maker_timeout_s=20, sleep=sleep, now_ms=now,
                        store=store), ex


def test_alo_filled_no_ioc():
    info = FakeInfo(fills=[fill(1, 0.02, 2999.9)])
    lx, ex = make([ok({"filled": {"totalSz": "0.02", "avgPx": "2999.9", "oid": 1}})], info)
    f = lx.execute(OrderIntent("ETH", 0.02, False, "open"), ETH)
    assert len(ex.orders) == 1
    assert ex.orders[0]["type"] == {"limit": {"tif": "Alo"}} and ex.orders[0]["px"] == 2999.9
    assert f.size == pytest.approx(0.02) and f.px == pytest.approx(2999.9) and f.fee == pytest.approx(0.01)


def test_alo_timeout_falls_back_to_ioc_remainder():
    info = FakeInfo(fills=[fill(1, 0.008, 2999.9, fee=0.001), fill(2, 0.012, 3001.0, fee=0.016)],
                    order_statuses=["open"] * 30)
    lx, ex = make([ok({"resting": {"oid": 1}}), ok({"filled": {"totalSz": "0.012", "avgPx": "3001", "oid": 2}})],
                  info)
    f = lx.execute(OrderIntent("ETH", 0.02, False, "open"), ETH)
    assert ex.cancels == [("ETH", 1)]
    ioc = ex.orders[1]
    assert ioc["type"] == {"limit": {"tif": "Ioc"}}
    assert ioc["sz"] == pytest.approx(0.012)
    assert ioc["px"] == pytest.approx(3030.0)  # mid * 1.01
    assert f.size == pytest.approx(0.02)
    assert f.px == pytest.approx((0.008 * 2999.9 + 0.012 * 3001.0) / 0.02)
    assert f.fee == pytest.approx(0.017)


def test_alo_rejected_goes_ioc():
    info = FakeInfo(fills=[fill(5, 0.02, 2970.0, side="A")])
    lx, ex = make([ok({"error": "Post only order would have immediately matched, bbo was 2999.9@3000.1"}),
                   ok({"filled": {"totalSz": "0.02", "avgPx": "2970", "oid": 5}})], info)
    f = lx.execute(OrderIntent("ETH", -0.02, False, "open"), ETH)
    assert [o["type"]["limit"]["tif"] for o in ex.orders] == ["Alo", "Ioc"]
    assert ex.orders[1]["px"] == pytest.approx(2970.0) and ex.orders[1]["is_buy"] is False
    assert f.size == pytest.approx(-0.02)


def test_reduce_only_propagates():
    info = FakeInfo(fills=[fill(9, 0.02, 3000.1, side="A")])
    lx, ex = make([ok({"error": "Post only order would have immediately matched"}),
                   ok({"filled": {"totalSz": "0.02", "avgPx": "3000", "oid": 9}})], info)
    lx.execute(OrderIntent("ETH", -0.02, True, "close"), ETH)
    assert all(o["ro"] for o in ex.orders)


def test_error_status_raises():
    lx, _ = make([{"status": "err", "response": "User or API Wallet does not exist."}], FakeInfo())
    with pytest.raises(RuntimeError, match="does not exist"):
        lx.execute(OrderIntent("ETH", 0.02, False, "open"), ETH)


def test_order_level_error_raises():
    lx, _ = make([ok({"error": "Order must have minimum value of $10."})], FakeInfo())
    with pytest.raises(RuntimeError, match="minimum value"):
        lx.execute(OrderIntent("ETH", 0.002, False, "open"), ETH)


def test_ioc_no_fill_returns_none():
    lx, ex = make([ok({"error": "Post only order would have immediately matched"}),
                   ok({"error": "Order could not immediately match against any resting orders."})], FakeInfo())
    assert lx.execute(OrderIntent("ETH", 0.02, False, "open"), ETH) is None


def test_sync_stop_replaces_only_on_change():
    lx, ex = make([ok({"resting": {"oid": 11}}), ok({"resting": {"oid": 12}})], FakeInfo())
    pos = Position("ETH", -0.02, 3000.0, 0.0)
    lx.sync_stop("ETH", pos, 3250.0, ETH)
    o = ex.orders[0]
    assert o["type"] == {"trigger": {"triggerPx": 3250.0, "isMarket": True, "tpsl": "sl"}}
    assert o["ro"] is True and o["is_buy"] is True and o["sz"] == 0.02 and o["px"] == pytest.approx(3575.0)
    lx.sync_stop("ETH", pos, 3250.5, ETH)  # < 0.1% change
    assert len(ex.orders) == 1
    lx.sync_stop("ETH", Position("ETH", -0.03, 3000.0, 0.0), 3250.0, ETH)
    assert ex.cancels == [("ETH", 11)] and len(ex.orders) == 2
    lx.sync_stop("ETH", None, None, ETH)
    assert ex.cancels[-1] == ("ETH", 12)


def test_stops_recovered_from_open_orders():
    info = FakeInfo(open_orders=[{"coin": "ETH", "oid": 77, "isTrigger": True, "reduceOnly": True,
                                  "triggerPx": "3250.0", "sz": "0.02", "orderType": "Stop Market"}])
    lx, ex = make([], info)
    lx.sync_stop("ETH", Position("ETH", -0.02, 3000.0, 0.0), 3250.0, ETH)
    assert ex.orders == []  # already in place


def test_stopped_coins_from_stop_oid_fills():
    clock = {"t": 1_000_000}
    info = FakeInfo()
    lx, ex = make([ok({"resting": {"oid": 11}})], info, clock)
    lx.sync_stop("ETH", Position("ETH", -0.02, 3000.0, 0.0), 3250.0, ETH)
    assert lx.stopped_coins({"ETH": ETH}) == set()
    clock["t"] += 5000
    info.fills.append(fill(11, 0.02, 3251.0, t=clock["t"]))
    info.fills.append(fill(99, 0.01, 3000.0, t=clock["t"]))  # unrelated fill
    assert lx.stopped_coins({"ETH": ETH}) == {"ETH"}
    assert lx.stopped_coins({"ETH": ETH}) == set()


def test_ensure_leverage_cross():
    lx, ex = make([], FakeInfo())
    lx.ensure_leverage("ETH", 3)
    assert ex.leverage == [(3, "ETH", True)]


def test_position_wide_stop_not_adopted():
    # sz "0.0" = a whole-position TP/SL set by hand in the UI; the bot's own stops always carry a size
    info = FakeInfo(open_orders=[{"coin": "ETH", "oid": 78, "isTrigger": True, "reduceOnly": True,
                                  "triggerPx": "3250.0", "sz": "0.0", "orderType": "Stop Market"}])
    lx, ex = make([ok({"resting": {"oid": 12}})], info)
    assert lx.stops == {}
    lx.sync_stop("ETH", Position("ETH", -0.02, 3000.0, 0.0), 3250.0, ETH)
    assert ex.cancels == []


def test_stop_fired_while_down_detected_after_restart():
    # review C2: stop oids and fill-check time survive a restart
    from store import Store

    store = Store(":memory:")
    clock = {"t": 1_000_000}
    info = FakeInfo()
    lx, ex = make([ok({"resting": {"oid": 11}})], info, clock, store=store)
    lx.sync_stop("ETH", Position("ETH", -0.02, 3000.0, 0.0), 3250.0, ETH)
    assert lx.stopped_coins({"ETH": ETH}) == set()
    # bot goes down; stop fires at t+5s; bot restarts at t+60s with the stop no longer open
    info.fills.append(fill(11, 0.02, 3251.0, t=clock["t"] + 5000))
    clock["t"] += 60_000
    lx2, _ = make([], info, clock, store=store)
    assert lx2.stopped_coins({"ETH": ETH}) == {"ETH"}


class RaisingInfo(FakeInfo):
    def query_order_by_oid(self, user, oid):
        raise TimeoutError("status read timed out")


def test_resting_order_always_cancelled_on_error():
    # review I2: never leave an untracked resting order behind
    lx, ex = make([ok({"resting": {"oid": 1}})], RaisingInfo())
    with pytest.raises(TimeoutError):
        lx.execute(OrderIntent("ETH", 0.02, False, "open"), ETH)
    assert ex.cancels == [("ETH", 1)]


class FilledAtCancelInfo(FakeInfo):
    """Order stays 'open' through the wait, fills right before the cancel; the fill isn't in user fills yet."""

    def __init__(self):
        super().__init__(order_statuses=["open"] * 20 + ["filled"])


def test_fill_racing_cancel_does_not_double():
    # review I3: re-check the order after cancelling instead of trusting (possibly lagging) fills
    lx, ex = make([ok({"resting": {"oid": 1}})], FilledAtCancelInfo())
    lx.execute(OrderIntent("ETH", 0.02, False, "open"), ETH)
    assert len(ex.orders) == 1  # no IOC for the remainder


def test_close_goes_straight_to_ioc():
    # review I5: closes skip post-only (no 20s wait, no maker-only rejection path)
    info = FakeInfo(fills=[fill(9, 0.02, 2999.0, side="A")])
    lx, ex = make([ok({"filled": {"totalSz": "0.02", "avgPx": "2999", "oid": 9}})], info)
    f = lx.execute(OrderIntent("ETH", -0.02, True, "close"), ETH)
    assert [o["type"] for o in ex.orders] == [{"limit": {"tif": "Ioc"}}]
    assert ex.orders[0]["ro"] is True and f.size == pytest.approx(-0.02)
