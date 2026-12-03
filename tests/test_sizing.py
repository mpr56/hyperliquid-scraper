import pytest

from sizing import plan_orders, round_price, round_size


def test_round_size_toward_zero():
    assert round_size(-0.0031239, 5) == -0.00312
    assert round_size(0.0031299, 5) == 0.00312
    assert round_size(12.9, 0) == 12


def test_round_price():
    assert round_price(52938.47, 5) == 52938.0
    assert round_price(31.234567, 2) == 31.235
    assert round_price(0.0123456, 0) == 0.012346


def test_drift_skip(risk, markets):
    intents, skips = plan_orders({"BTC": -0.0030}, {"BTC": -0.0028}, markets, risk)
    assert intents == []
    assert [(s.coin, s.reason) for s in skips] == [("BTC", "drift")]


def test_below_min_skip(risk, markets):
    # desired 0.003 ETH ($9) from flat
    intents, skips = plan_orders({"ETH": 0.003}, {}, markets, risk)
    assert intents == []
    assert skips[0].reason == "below_min"


def test_full_close_exempt_from_min(risk, markets):
    # $4 of BTC held, desired 0
    intents, skips = plan_orders({"BTC": 0}, {"BTC": -0.00008}, markets, risk)
    assert len(intents) == 1
    assert intents[0].size == pytest.approx(0.00008)
    assert intents[0].reduce_only is True


def test_open_from_zero(risk, markets):
    intents, skips = plan_orders({"BTC": -0.003}, {}, markets, risk)
    assert len(intents) == 1
    assert intents[0].size == pytest.approx(-0.003)
    assert intents[0].reduce_only is False


def test_partial_reduce_is_reduce_only(risk, markets):
    intents, _ = plan_orders({"BTC": -0.001}, {"BTC": -0.003}, markets, risk)
    assert intents[0].size == pytest.approx(0.002) and intents[0].reduce_only


def test_flip_splits_into_close_and_open(risk, markets):
    intents, _ = plan_orders({"BTC": 0.002}, {"BTC": -0.003}, markets, risk)
    assert [(round(i.size, 6), i.reduce_only) for i in intents] == [(0.003, True), (0.002, False)]


def test_rounds_to_zero_skip(risk, markets):
    # desired 0.000004 BTC rounds to 0 at 5 decimals while current is flat: nothing to do, not an error
    intents, skips = plan_orders({"BTC": 0.000004}, {}, markets, risk)
    assert intents == []
    assert skips and skips[0].reason in ("below_min", "rounds_to_zero")


def test_round_size_ignores_float_noise():
    assert round_size(5e-05 * (-149.2 - -69.2), 5) == -0.004
    assert round_size(0.1 + 0.2, 1) == 0.3
