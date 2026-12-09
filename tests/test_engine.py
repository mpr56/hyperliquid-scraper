from dataclasses import replace

import pytest

from engine import Engine, ReadError
from paper import PaperExecutor
from state import AccountSnapshot, Market, Position
from store import Store

NAVIER = "0xd9012a0c82242b04ee09e45e98b24903f982d975"


class FakeReader:
    def __init__(self):
        self.sizes = {}
        self.equity = 4e6
        self.mids = {"BTC": 50000.0, "ETH": 3000.0}
        self.fail = False

    def account(self, address):
        if self.fail:
            raise ConnectionError("api down")
        pos = {c: Position(c, s, 1.0, 0.0) for c, s in self.sizes.items() if s}
        return AccountSnapshot(address, self.equity, pos, 0)

    def markets(self):
        if self.fail:
            raise ConnectionError("api down")
        return {c: Market(c, 5 if c == "BTC" else 4, m, 1e9, 40) for c, m in self.mids.items()}


class RecAlerts:
    def __init__(self):
        self.msgs = []

    def send(self, text):
        self.msgs.append(text)


class Clock:
    def __init__(self):
        self.t = 1_800_000_000_000

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += int(seconds * 1000)


@pytest.fixture
def env(cfg, tmp_path):
    cfg = replace(cfg, kill_file=str(tmp_path / "KILL"))
    store = Store(":memory:")
    reader = FakeReader()
    alerts = RecAlerts()
    clock = Clock()
    paper = PaperExecutor(store, cfg.paper_start_equity)
    eng = Engine(cfg, store, reader, paper, alerts, clock)

    def step(sizes, seconds=60, trigger="poll"):
        clock.advance(seconds)
        reader.sizes = dict(sizes)
        return eng.run_once(trigger)

    return {"cfg": cfg, "store": store, "reader": reader, "alerts": alerts, "clock": clock, "paper": paper,
            "eng": eng, "step": step, "tmp": tmp_path}


def test_engine_first_pass_baselines(env):
    r = env["step"]({"BTC": -69.2})
    assert r.intents == [] and r.events == []
    assert env["alerts"].msgs == ["👀 Watching navier: ignoring his 1 current position\nBTC short 69.2\n"
                                  "Only his moves from now on get copied."]
    assert env["paper"].positions() == {}


def test_engine_open_copies_scaled(env):
    env["step"]({"BTC": -69.2})
    r = env["step"]({"BTC": -69.2, "ETH": 100})
    assert [(i.coin, round(i.size, 6)) for i in r.intents] == [("ETH", 0.005)]
    assert env["paper"].positions()["ETH"].szi == pytest.approx(0.005)


def test_engine_open_sends_one_combined_message(env):
    env["step"]({"BTC": -69.2})
    env["alerts"].msgs.clear()
    env["step"]({"BTC": -69.2, "ETH": 100})
    assert env["alerts"].msgs == ["🟢 navier opened ETH long\n"
                                  "Him: flat → 100 ETH (+$300k, 8% of his account)\n"
                                  "You: bought 0.005 ETH @ $3,000 = $15.00\n"
                                  "Paper balance: $199.99"]


def test_engine_mutes_trim_of_uncopied_position(env):
    env["step"]({"BTC": -69.2})
    env["alerts"].msgs.clear()
    r = env["step"]({"BTC": -30.0})
    assert [e.kind for e in r.events] == ["trim"]
    assert env["alerts"].msgs == []


def test_engine_second_pass_same_snapshot_no_orders(env):
    env["step"]({"BTC": -69.2})
    env["step"]({"BTC": -69.2, "ETH": 100})
    r = env["step"]({"BTC": -69.2, "ETH": 100}, seconds=1, trigger="fill")
    assert r.intents == []
    assert env["paper"].positions()["ETH"].szi == pytest.approx(0.005)


def test_engine_close_follows(env):
    env["step"]({"BTC": -69.2})
    env["step"]({"BTC": -69.2, "ETH": 100})
    r = env["step"]({"BTC": -69.2})
    assert len(r.intents) == 1 and r.intents[0].reduce_only
    assert env["paper"].positions() == {}


def test_engine_stale_gap_skips_add_follows_trim(env):
    env["step"]({})
    env["step"]({"ETH": 400})
    assert env["paper"].positions()["ETH"].szi == pytest.approx(0.02)
    r = env["step"]({"ETH": 1200}, seconds=600)
    assert not r.fresh
    assert [e.kind for e in r.events] == ["skip_stale"]
    assert r.intents == []
    r = env["step"]({"ETH": 600})
    assert r.fresh
    assert env["paper"].positions()["ETH"].szi == pytest.approx(0.01)


def test_engine_stop_locks_coin(env):
    env["step"]({})
    env["step"]({"ETH": -400})
    assert env["paper"].positions()["ETH"].szi == pytest.approx(-0.02)
    env["reader"].mids["ETH"] = 3300.0  # stop at 3000 * (1 + 0.25/3) = 3250
    env["step"]({"ETH": -400})
    assert env["paper"].positions() == {}
    assert any("stop" in m.lower() for m in env["alerts"].msgs)
    r = env["step"]({"ETH": -800})
    assert [e.kind for e in r.events] == ["skip_locked"]
    assert r.intents == []
    assert env["paper"].positions() == {}


class FlakyExecutor:
    def __init__(self, inner, fail_coin):
        self.inner = inner
        self.fail_coin = fail_coin

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def execute(self, intent, market):
        if intent.coin == self.fail_coin:
            self.fail_coin = None
            raise RuntimeError("Order must have minimum value of $10")
        return self.inner.execute(intent, market)


def test_engine_executor_error_isolated_per_coin(env):
    env["eng"].executor = FlakyExecutor(env["paper"], "ETH")
    env["step"]({"BTC": -69.2})
    r = env["step"]({"BTC": -149.2, "ETH": 100})
    assert len(r.errors) == 1 and "ETH" in r.errors[0]
    assert env["paper"].positions()["BTC"].szi == pytest.approx(-0.004)
    assert "ETH" not in env["paper"].positions()
    r = env["step"]({"BTC": -149.2, "ETH": 100})
    assert r.errors == []
    assert env["paper"].positions()["ETH"].szi == pytest.approx(0.005)


def test_engine_reader_failure_saves_nothing(env):
    env["step"]({"BTC": -69.2})
    before = env["store"].meta_get("last_ok_ms")
    env["reader"].fail = True
    env["alerts"].msgs.clear()
    with pytest.raises(ReadError, match="ConnectionError: api down"):
        env["step"]({"BTC": -69.2, "ETH": 100})
    assert env["store"].meta_get("last_ok_ms") == before
    assert env["alerts"].msgs == []  # main.py alerts only if reads keep failing
    env["reader"].fail = False
    # recovery within max_lag of the last good pass (a fill event 30s after the failed poll) is still fresh
    r = env["step"]({"BTC": -69.2, "ETH": 100}, seconds=30, trigger="fill")
    assert [(i.coin, round(i.size, 6)) for i in r.intents] == [("ETH", 0.005)]


def test_engine_kill_file_reduce_only(env):
    env["step"]({})
    env["step"]({"ETH": 100})
    (env["tmp"] / "KILL").write_text("")
    r = env["step"]({"ETH": 200})
    assert r.reduce_only and r.intents == []
    r = env["step"]({})
    assert len(r.intents) == 1 and r.intents[0].reduce_only
    assert env["paper"].positions() == {}


def test_engine_daily_loss_kill(env):
    env["step"]({})
    env["step"]({"ETH": -2000})  # 0.1 ETH short, $300
    env["reader"].mids["ETH"] = 3200.0  # -$20 = -10% of $200 (stop is at 3250, not hit)
    r = env["step"]({"ETH": -2200})
    assert r.reduce_only and r.intents == []
    assert any("daily loss" in m.lower() for m in env["alerts"].msgs)


def test_engine_tracker_mode_no_executor(env):
    eng = Engine(replace(env["cfg"], mode="tracker"), Store(":memory:"), env["reader"], None, env["alerts"],
                 env["clock"])
    env["reader"].sizes = {"BTC": -69.2}
    eng.run_once("poll")
    env["clock"].advance(60)
    env["reader"].sizes = {"BTC": -69.2, "ETH": 100}
    r = eng.run_once("poll")
    assert [e.kind for e in r.events] == ["open"]
    assert r.intents == []
    assert any("ETH" in m and "open" in m for m in env["alerts"].msgs)


class StopFailExecutor(FlakyExecutor):
    def sync_stop(self, coin, position, stop_px, market):
        raise RuntimeError("stop rejected")


def test_engine_stop_sync_failure_does_not_abort_pass(env):
    env["eng"].executor = StopFailExecutor(env["paper"], None)
    env["step"]({})
    r = env["step"]({"ETH": 100})
    assert env["paper"].positions()["ETH"].szi == pytest.approx(0.005)
    assert any("stop" in e for e in r.errors)
    assert env["store"].meta_get("last_ok_ms") == str(env["clock"].t)


class FailAfterExecute(FlakyExecutor):
    """positions() works until an order has gone out, then times out once."""

    def __init__(self, inner):
        super().__init__(inner, None)
        self.armed = False

    def execute(self, intent, market):
        self.armed = True
        return self.inner.execute(intent, market)

    def positions(self):
        if self.armed:
            self.armed = False
            raise TimeoutError("read timed out")
        return self.inner.positions()


def test_engine_failure_after_orders_keeps_copy(env):
    # review I1: a timeout after the order must not leave the copy unsaved (next pass would unwind it)
    env["eng"].executor = FailAfterExecute(env["paper"])
    env["step"]({})
    with pytest.raises(TimeoutError):
        env["step"]({"ETH": 400})
    assert env["paper"].positions()["ETH"].szi == pytest.approx(0.02)
    assert any("error" in m.lower() for m in env["alerts"].msgs)
    r = env["step"]({"ETH": 400})
    assert r.fresh and r.intents == []
    assert env["paper"].positions()["ETH"].szi == pytest.approx(0.02)


class FailEquityAfterStop(FlakyExecutor):
    def __init__(self, inner):
        super().__init__(inner, None)
        self.fail_next_equity = False

    def stopped_coins(self, markets):
        hit = self.inner.stopped_coins(markets)
        if hit:
            self.fail_next_equity = True
        return hit

    def equity(self):
        if self.fail_next_equity:
            self.fail_next_equity = False
            raise TimeoutError("read timed out")
        return self.inner.equity()


def test_engine_stop_lock_survives_later_failure(env):
    # review C1: lock must be saved even if a later read in the same pass fails
    env["eng"].executor = FailEquityAfterStop(env["paper"])
    env["step"]({})
    env["step"]({"ETH": -400})
    env["reader"].mids["ETH"] = 3300.0
    with pytest.raises(TimeoutError):
        env["step"]({"ETH": -400})
    assert env["paper"].positions() == {}
    r = env["step"]({"ETH": -400})
    assert r.intents == []
    assert env["paper"].positions() == {}


def test_engine_repeat_order_error_alerted_once(env):
    class AlwaysFail(FlakyExecutor):
        def execute(self, intent, market):
            raise RuntimeError("Order must have minimum value of $10")

    env["eng"].executor = AlwaysFail(env["paper"], None)
    env["step"]({})
    env["step"]({"ETH": 400})
    env["step"]({"ETH": 400})
    env["step"]({"ETH": 400})
    assert sum("order failed" in m for m in env["alerts"].msgs) == 1
