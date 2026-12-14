from dataclasses import replace

import pytest

from config import load_config
from engine import Engine, ReadError
from paper import PaperExecutor
from state import AccountSnapshot, Market, Position
from store import Store

NAVIER = "0xd9012a0c82242b04ee09e45e98b24903f982d975"


class FakeReader:
    def __init__(self):
        self.sizes = {}  # every leader's positions, unless `by_address` has his own
        self.by_address = {}
        self.equity = 4e6
        self.pnl = {}  # address -> all-time PnL
        self.mids = {"BTC": 50000.0, "ETH": 3000.0}
        self.oi = {}
        self.volume = {}
        self.fail = False

    def account(self, address):
        if self.fail:
            raise ConnectionError("api down")
        sizes = self.by_address.get(address, self.sizes)
        pos = {c: Position(c, s, 1.0, 0.0) for c, s in sizes.items() if s}
        return AccountSnapshot(address, self.equity, pos, 0, self.pnl.get(address))

    def markets(self):
        if self.fail:
            raise ConnectionError("api down")
        return {c: Market(c, 5 if c == "BTC" else 4, m, self.oi.get(c, 1e9), 40, self.volume.get(c, 1e10))
                for c, m in self.mids.items()}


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


def make_env(cfg, tmp_path):
    cfg = replace(cfg, kill_file=str(tmp_path / "KILL"))
    store = Store(":memory:")
    reader = FakeReader()
    alerts = RecAlerts()
    clock = Clock()
    paper = PaperExecutor(store, cfg.paper_start_equity)
    eng = Engine(cfg, store, reader, paper, alerts, clock)

    def step(sizes=None, seconds=60, trigger="poll", **by_leader):
        """step({...}) moves every leader to these positions; step(navier={...}, ferall={...}) moves each one."""
        clock.advance(seconds)
        if sizes is not None:
            reader.sizes = dict(sizes)
        for name, pos in by_leader.items():
            reader.by_address[next(l.address for l in cfg.leaders if l.name == name)] = dict(pos)
        return eng.run_once(trigger)

    def set_risk(**kw):
        eng.cfg = replace(eng.cfg, risk=replace(eng.cfg.risk, **kw))

    return {"cfg": cfg, "store": store, "reader": reader, "alerts": alerts, "clock": clock, "paper": paper,
            "eng": eng, "step": step, "tmp": tmp_path, "set_risk": set_risk}


@pytest.fixture
def env(cfg, tmp_path):
    return make_env(cfg, tmp_path)


@pytest.fixture
def env2(tmp_path):
    """The repo config as is: navier and ferall at 50% each, $1,000 paper."""
    return make_env(load_config("config.yaml"), tmp_path)


NO_CAPS = {"max_position_share": None, "max_leader_exposure": None}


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
                                  "His copy: +0.005 ETH long\n"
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
    env["set_risk"](**NO_CAPS)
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
    env["set_risk"](**NO_CAPS)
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


# --- review 2026-12-13 ---------------------------------------------------------------------------------
# env2: navier and ferall at 50% of $1,000, both leaders at $4M -> k = 1000 * 0.5 / 4e6 = 1.25e-4


def test_netted_open_is_copied_and_alert_shows_net(env2):
    # review tests 1 and 6: ferall's +0.00104 BTC long against navier's -0.0091 short is 13% of the net.
    # It used to be a drift skip (and its alert a red "bought back"); now it's one buy, green, with a Net line.
    e = env2
    e["set_risk"](max_position_share=None)
    e["step"](navier={}, ferall={})
    e["step"](navier={"BTC": -72.8}, ferall={})
    assert e["paper"].positions()["BTC"].szi == pytest.approx(-0.0091)
    e["alerts"].msgs.clear()
    r = e["step"](navier={"BTC": -72.8}, ferall={"BTC": 8.32})
    assert [(i.coin, i.size) for i in r.intents] == [("BTC", 0.00104)]
    assert r.skips == []
    assert e["paper"].positions()["BTC"].szi == pytest.approx(-0.00806)
    lines = e["alerts"].msgs[0].splitlines()
    assert lines[:5] == ["🟢 ferall opened BTC long",
                         "Him: flat → 8.32 BTC (+$416k, 10% of his account)",
                         "His copy: +0.00104 BTC long",
                         "You: bought 0.00104 BTC @ $50,000 = $52.00",
                         "Net BTC: short 0.0091 → short 0.00806 (offsets navier)"]


def test_open_then_close_leaves_no_crumb(env2):
    # review test 2: navier's copy is off the size grid (-0.0091012); ferall opens -0.0020904 then closes.
    # Truncating each order left 0.00001 BTC behind; snapping the target trades back exactly what it bought.
    e = env2
    e["set_risk"](max_position_share=None)
    e["step"](navier={}, ferall={})
    e["step"](navier={"BTC": -72.8096}, ferall={})
    start = e["paper"].positions()["BTC"].szi
    assert start == pytest.approx(-0.0091)
    r = e["step"](navier={"BTC": -72.8096}, ferall={"BTC": -16.7232})
    assert [(i.coin, i.size) for i in r.intents] == [("BTC", -0.00209)]
    r = e["step"](navier={"BTC": -72.8096}, ferall={})
    assert [(i.coin, i.size) for i in r.intents] == [("BTC", 0.00209)]
    assert e["paper"].positions()["BTC"].szi == pytest.approx(start, abs=1e-12)
    r = e["step"](navier={"BTC": -72.8096}, ferall={})
    assert r.intents == []


def test_blocked_add_does_not_fire_later(env):
    # review test 3: an add on a coin under the open interest floor is skipped for good, not saved for later
    e = env
    e["step"]({})
    e["reader"].oi["ETH"] = 1e6  # under the $2M floor
    e["alerts"].msgs.clear()
    r = e["step"]({"ETH": 400})
    assert r.intents == []
    assert e["store"].load_copy_state("navier")["ETH"].target == 0
    assert e["alerts"].msgs[0].splitlines()[0] == "⚪ navier opened ETH long (not copied)"
    assert e["alerts"].msgs[0].splitlines()[-1].startswith("You: skipped, market too thin ($1M open interest")
    e["reader"].oi["ETH"] = 1e9  # market recovers: nothing to catch up on
    r = e["step"]({"ETH": 400})
    assert r.intents == [] and "ETH" not in e["paper"].positions()
    r = e["step"]({"ETH": 600})  # his next add is copied, and only that add
    assert [(i.coin, round(i.size, 6)) for i in r.intents] == [("ETH", 0.01)]
    skips = e["store"].skips_between(0, 2**62)
    assert [(s["coin"], s["reason"]) for s in skips] == [("ETH", "thin_market")]


def test_add_during_kill_file_is_dropped(env):
    e = env
    e["step"]({})
    e["step"]({"ETH": 100})
    (e["tmp"] / "KILL").write_text("")
    r = e["step"]({"ETH": 200})
    assert r.reduce_only and r.intents == []
    (e["tmp"] / "KILL").unlink()
    r = e["step"]({"ETH": 200})
    assert r.intents == []  # the add made while reduce-only is gone, not opened now at a new price
    assert e["paper"].positions()["ETH"].szi == pytest.approx(0.005)


def test_increase_too_big_for_daily_volume_is_dropped(env):
    e = env
    e["step"]({})
    e["reader"].volume["ETH"] = 50_000  # 0.1% of it is $50; the copy would be $60
    r = e["step"]({"ETH": 400})
    assert r.intents == []
    assert [s["reason"] for s in e["store"].skips_between(0, 2**62)] == ["order_too_big"]


def test_leader_cap_scales_his_copy_to_his_slice(env2):
    # review test 4: navier goes 2.4x his account -> his copy is scaled to 1.0x of his $500 slice
    e = env2
    e["set_risk"](max_position_share=None)
    e["step"](navier={}, ferall={})
    e["alerts"].msgs.clear()
    r = e["step"](navier={"BTC": -192.0}, ferall={})  # $9.6M = 2.4x of $4M; raw copy -0.024 BTC = $1,200
    assert [(i.coin, i.size) for i in r.intents] == [("BTC", -0.01)]  # $500
    assert "His copy: -0.01 BTC short" in e["alerts"].msgs[0]
    assert "Note: navier's copy cut to 42% of this move by your 1x per-leader cap" in e["alerts"].msgs[0]
    assert [s["reason"] for s in e["store"].skips_between(0, 2**62)] == ["leader_cap"]
    assert e["store"].load_copy_state("navier")["BTC"].target == pytest.approx(-0.01)


def test_leader_cap_does_not_trade_on_price_moves(env2):
    # capped at his slice, a 3% BTC rise must not buy back (the cap applies when he trades, not on price)
    e = env2
    e["set_risk"](max_position_share=None)
    e["step"](navier={}, ferall={})
    e["step"](navier={"BTC": -192.0}, ferall={})
    e["reader"].mids["BTC"] = 51500.0  # under the stop at 54,167
    r = e["step"](navier={"BTC": -192.0}, ferall={})
    assert r.intents == []
    r = e["step"](navier={"BTC": -230.0}, ferall={})  # he adds while over his cap: nothing more is copied
    assert r.intents == []
    r = e["step"](navier={"BTC": -115.0}, ferall={})  # he halves: we halve
    assert [(i.coin, i.size) for i in r.intents] == [("BTC", 0.005)]


def test_coin_cap_is_on(env2):
    e = env2
    e["step"](navier={}, ferall={})
    r = e["step"](navier={"BTC": -192.0}, ferall={})
    assert [(i.coin, i.size) for i in r.intents] == [("BTC", -0.006)]  # 30% of $1,000


def test_stale_and_locked_skips_are_logged(env):
    e = env
    e["step"]({})
    e["step"]({"ETH": 400}, seconds=600)
    reasons = [s["reason"] for s in e["store"].skips_between(0, 2**62)]
    assert reasons == ["stale"]


def test_events_record_the_mid_and_sleeves_track_pnl(env):
    e = env
    e["step"]({})
    e["step"]({"ETH": 400})  # copy +0.02 ETH at 3000
    e["reader"].mids["ETH"] = 3100.0
    e["step"]({"ETH": 200})  # trim to 0.01 at 3100: +$1 realised, +$1 open
    rows = e["store"]._query("SELECT kind, px FROM copy_events ORDER BY time_ms")
    assert [(r["kind"], r["px"]) for r in rows] == [("open", 3000.0), ("trim", 3100.0)]
    series = e["store"].equity_series("sleeve:navier", 0, 2**62)
    assert [round(v, 6) for _, v in series] == [0.0, 0.0, 2.0]


def test_leader_pnl_is_recorded(env):
    e = env
    e["reader"].pnl[e["cfg"].leaders[0].address] = 1234.5
    e["step"]({})
    assert e["store"].equity_series("pnl:navier", 0, 2**62)[-1][1] == 1234.5
