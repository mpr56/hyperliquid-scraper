import pytest

from copy_model import CoinCopy, apply_snapshot, compute_k, init_state, lock

K = 1e-4


def test_preexisting_ignored():
    state = init_state({"BTC": -69.2})
    new, events = apply_snapshot(state, {"BTC": -69.2}, K, fresh=True)
    assert events == []
    assert new["BTC"].target == 0


def test_open_fresh():
    new, events = apply_snapshot({}, {"ETH": 10}, K, fresh=True)
    assert new["ETH"].target == pytest.approx(0.001)
    assert [e.kind for e in events] == ["open"]


def test_add_to_preexisting_copies_delta():
    state = init_state({"BTC": -69.2})
    new, events = apply_snapshot(state, {"BTC": -79.2}, K, fresh=True)
    assert new["BTC"].target == pytest.approx(-0.001)
    assert events[0].kind == "add"


def test_trim_scales_proportionally():
    state = {"BTC": CoinCopy(leader_prev=-80, target=-0.004)}
    new, events = apply_snapshot(state, {"BTC": -60}, K, fresh=True)
    assert new["BTC"].target == pytest.approx(-0.003)
    assert events[0].kind == "trim"


def test_trim_preexisting_is_noop():
    state = init_state({"BTC": -69.2})
    new, events = apply_snapshot(state, {"BTC": -50}, K, fresh=True)
    assert new["BTC"].target == 0
    assert events[0].kind == "trim"


def test_close_zeros_and_unlocks():
    state = {"BTC": CoinCopy(leader_prev=-10, target=0, locked=True)}
    new, events = apply_snapshot(state, {}, K, fresh=True)
    assert events[0].kind == "close"
    assert "BTC" not in new or (new["BTC"].target == 0 and not new["BTC"].locked)


def test_flip_fresh():
    state = {"BTC": CoinCopy(leader_prev=-10, target=-0.001)}
    new, events = apply_snapshot(state, {"BTC": 5}, K, fresh=True)
    assert new["BTC"].target == pytest.approx(0.0005)
    assert events[0].kind == "flip"


def test_flip_stale_only_closes():
    state = {"BTC": CoinCopy(leader_prev=-10, target=-0.001)}
    new, events = apply_snapshot(state, {"BTC": 5}, K, fresh=False)
    assert new["BTC"].target == 0
    assert new["BTC"].leader_prev == 5


def test_stale_add_skipped_then_trim_uses_new_prev():
    state = {"ETH": CoinCopy(leader_prev=10, target=0.001)}
    new, events = apply_snapshot(state, {"ETH": 20}, K, fresh=False)
    assert new["ETH"].target == pytest.approx(0.001)
    assert events[0].kind == "skip_stale"
    assert new["ETH"].leader_prev == 20
    new2, _ = apply_snapshot(new, {"ETH": 10}, K, fresh=True)
    assert new2["ETH"].target == pytest.approx(0.0005)


def test_locked_ignores_adds():
    state = {"BTC": CoinCopy(leader_prev=-10, target=0, locked=True)}
    new, events = apply_snapshot(state, {"BTC": -20}, K, fresh=True)
    assert new["BTC"].target == 0
    assert new["BTC"].locked
    assert events[0].kind == "skip_locked"


def test_locked_flip_unlocks_and_opens():
    state = {"BTC": CoinCopy(leader_prev=-10, target=0, locked=True)}
    new, _ = apply_snapshot(state, {"BTC": 5}, K, fresh=True)
    assert not new["BTC"].locked
    assert new["BTC"].target == pytest.approx(0.0005)


def test_apply_is_pure():
    state = {"BTC": CoinCopy(leader_prev=-80, target=-0.004)}
    apply_snapshot(state, {"BTC": -60}, K, fresh=True)
    assert state["BTC"].target == -0.004


def test_lock_sets_target_zero():
    state = {"BTC": CoinCopy(leader_prev=-10, target=-0.001)}
    new = lock(state, "BTC")
    assert new["BTC"].locked and new["BTC"].target == 0 and new["BTC"].leader_prev == -10


def test_lock_noop_when_leader_not_in_coin():
    # nothing for this leader to close later, so a lock would block his next fresh open forever
    assert lock({}, "ETH") == {}


def test_compute_k():
    assert compute_k(1.0, 200, 1.0, 4e6) == pytest.approx(5e-5)
