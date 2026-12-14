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
    noted = {n.coin for n in notes}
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


def test_position_share_cap(risk, markets):
    # 88% of a $200 account in BTC at 50k = 0.00352 BTC
    off = replace(risk, max_position_share=None)
    desired, _ = desired_sizes({"BTC": -0.00352}, {}, markets, 200, off, reduce_only_mode=False)
    assert desired["BTC"] == pytest.approx(-0.00352)
    capped, notes = desired_sizes({"BTC": -0.00352}, {}, markets, 200, risk, reduce_only_mode=False)
    assert risk.max_position_share == 0.3
    assert capped["BTC"] == pytest.approx(-0.0012)  # $60
    assert [n.code for n in notes] == ["coin_cap"]


def test_total_exposure_scales_increases_only(risk, markets):
    # equity 200 -> cap 300. BTC held $250 (0.005), new ETH wants $100 -> only $50 fits
    desired, notes = desired_sizes({"BTC": 0.005, "ETH": 100 / 3000}, {"BTC": 0.005}, markets, 200,
                                   replace(risk, max_position_share=None), reduce_only_mode=False)
    assert desired["BTC"] == pytest.approx(0.005)
    assert desired["ETH"] * 3000 == pytest.approx(50)
    assert [(n.coin, n.code) for n in notes] == [("ETH", "total_cap")]


def test_total_exposure_reductions_alone_over_cap(risk, markets):
    # held $400 BTC on $200 equity (over cap), ETH open wanted -> f = 0
    desired, _ = desired_sizes({"BTC": 0.008, "ETH": 0.01}, {"BTC": 0.008}, markets, 200,
                               replace(risk, max_position_share=None), reduce_only_mode=False)
    assert desired["ETH"] == 0
    assert desired["BTC"] == pytest.approx(0.008)


def test_stop_price():
    assert stop_price(-0.003, 60000, 3, 0.25) == pytest.approx(65000)
    assert stop_price(0.1, 100, 3, 0.25) == pytest.approx(91.6667, rel=1e-5)


def test_daily_kill():
    assert daily_kill_hit(200, 180, 0.10) is True
    assert daily_kill_hit(200, 181, 0.10) is False


def test_blocked_reason_codes(risk, markets):
    from risk import blocked_reason

    assert blocked_reason("NOPE", markets, risk, False) == ("no_market", "no market data")
    assert blocked_reason("TINY", markets, risk, False)[0] == "thin_market"  # $1M OI under the $2M floor
    assert blocked_reason("BTC", markets, risk, False) is None
    assert blocked_reason("BTC", markets, risk, True)[0] == "reduce_only"
    assert blocked_reason("BTC", markets, replace(risk, coin_blocklist=("BTC",)), False)[0] == "blocklist"


def test_order_share_of_volume(risk, markets):
    from risk import blocked_reason

    # HYPE: $500M daily volume -> 0.1% is $500k; a $10 order passes, a $600k one doesn't
    assert blocked_reason("HYPE", markets, risk, False, increase_sz=10 / 30) is None
    code, text = blocked_reason("HYPE", markets, risk, False, increase_sz=600_000 / 30)
    assert code == "order_too_big"
    assert text == "order too big for this market ($600k is over 0.1% of its $500M daily volume)"
    # desired_sizes checks only the increase: a reduction always passes
    thin = replace(risk, max_position_share=None)
    desired, notes = desired_sizes({"HYPE": 100.0}, {"HYPE": 30_000.0}, markets, 1e6, thin, reduce_only_mode=False)
    assert desired["HYPE"] == 100.0 and notes == []

