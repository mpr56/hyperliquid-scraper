from dataclasses import replace

import pytest

from risk import daily_kill_hit, desired_sizes, restrict_to_reduce, stop_price


def test_restrict_to_reduce():
    assert restrict_to_reduce(-0.002, -0.001) == -0.001
    assert restrict_to_reduce(0.001, -0.001) == 0
    assert restrict_to_reduce(-0.0005, -0.001) == -0.0005
    assert restrict_to_reduce(0.001, 0) == 0
    assert restrict_to_reduce(0, -0.001) == 0


def test_desired_unknown_or_blocked_coin_reduce_only(risk, markets):
    r = replace(risk, coin_blocklist=("HYPE",))
    targets = {"NEWCOIN": 1.0, "HYPE": -2.0, "TINY": 5.0}
    current = {"HYPE": -1.0, "NEWCOIN": 0.0}
    desired, notes = desired_sizes(targets, current, markets, 10_000, r, reduce_only_mode=False)
    assert desired["NEWCOIN"] == 0
    assert desired["HYPE"] == -1.0
    assert desired["TINY"] == 0
    noted = {c for c, _ in notes}
    assert {"NEWCOIN", "HYPE", "TINY"} <= noted


def test_unknown_coin_held_closes(risk, markets):
    desired, _ = desired_sizes({}, {"GONE": 3.0}, markets, 1000, risk, reduce_only_mode=False)
    assert desired["GONE"] == 0


def test_allowlist(risk, markets):
    r = replace(risk, coin_allowlist=("BTC",))
    desired, _ = desired_sizes({"BTC": 0.001, "ETH": 0.01}, {}, markets, 1000, r, reduce_only_mode=False)
    assert desired["BTC"] == 0.001 and desired["ETH"] == 0


def test_reduce_only_mode_never_grows(risk, markets):
    desired, _ = desired_sizes({"BTC": -0.004, "ETH": 0.02}, {"BTC": -0.002, "ETH": 0.05}, markets, 1000, risk,
                               reduce_only_mode=True)
    assert desired["BTC"] == -0.002
    assert desired["ETH"] == 0.02


def test_position_share_off_by_default(risk, markets):
    # 88% of a $200 account in BTC at 50k = 0.00352 BTC
    desired, _ = desired_sizes({"BTC": -0.00352}, {}, markets, 200, risk, reduce_only_mode=False)
    assert desired["BTC"] == pytest.approx(-0.00352)
    capped, _ = desired_sizes({"BTC": -0.00352}, {}, markets, 200, replace(risk, max_position_share=0.6),
                              reduce_only_mode=False)
    assert capped["BTC"] == pytest.approx(-0.0024)


def test_total_exposure_scales_increases_only(risk, markets):
    # equity 200 -> cap 300. BTC held $250 (0.005), new ETH wants $100 -> only $50 fits
    desired, notes = desired_sizes({"BTC": 0.005, "ETH": 100 / 3000}, {"BTC": 0.005}, markets, 200, risk,
                                   reduce_only_mode=False)
    assert desired["BTC"] == pytest.approx(0.005)
    assert desired["ETH"] * 3000 == pytest.approx(50)
    assert any(c == "ETH" for c, _ in notes)


def test_total_exposure_reductions_alone_over_cap(risk, markets):
    # held $400 BTC on $200 equity (over cap), ETH open wanted -> f = 0
    desired, _ = desired_sizes({"BTC": 0.008, "ETH": 0.01}, {"BTC": 0.008}, markets, 200, risk,
                               reduce_only_mode=False)
    assert desired["ETH"] == 0
    assert desired["BTC"] == pytest.approx(0.008)


def test_stop_price():
    assert stop_price(-0.003, 60000, 3, 0.25) == pytest.approx(65000)
    assert stop_price(0.1, 100, 3, 0.25) == pytest.approx(91.6667, rel=1e-5)


def test_daily_kill():
    assert daily_kill_hit(200, 180, 0.10) is True
    assert daily_kill_hit(200, 181, 0.10) is False
