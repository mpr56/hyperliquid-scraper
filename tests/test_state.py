import json
import os

import pytest

from state import parse_account, parse_markets

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
NAVIER = "0xd9012a0c82242b04ee09e45e98b24903f982d975"


def _load(name):
    with open(os.path.join(FIX, name)) as f:
        return json.load(f)


def test_parse_account_navier():
    us = _load("navier_user_state.json")
    pf = _load("navier_portfolio.json")
    snap = parse_account(NAVIER, us, pf)
    assert snap.positions["BTC"].szi == pytest.approx(-69.2, abs=0.1)
    assert snap.positions["HYPE"].szi == pytest.approx(-3739, abs=1)
    assert snap.positions["BTC"].entry_px > 0
    day = dict(pf)["day"]["accountValueHistory"][-1][1]
    assert snap.equity == pytest.approx(float(day))
    assert 3.5e6 < snap.equity < 4.5e6  # not the double-counted ~4.65M
    assert set(snap.sizes()) == {"BTC", "HYPE"}
    assert snap.time_ms == us["time"]


def test_parse_markets():
    markets = parse_markets(_load("meta_and_asset_ctxs.json"))
    btc = markets["BTC"]
    assert btc.sz_decimals == 5
    assert btc.max_leverage == 40
    assert btc.open_interest_usd > 50e6
    assert btc.mid > 0
    low = [m for m in markets.values() if m.coin not in ("BTC", "ETH", "HYPE")]
    assert low and low[0].open_interest_usd < 50e6


def test_markets_have_day_volume():
    markets = parse_markets(_load("meta_and_asset_ctxs.json"))
    assert markets["BTC"].day_volume_usd > 1e8


def test_account_pnl_comes_from_all_time_window():
    us = _load("navier_user_state.json")
    pf = _load("navier_portfolio.json")
    assert parse_account(NAVIER, us, pf).pnl is None  # fixture has only "day"
    day = dict(pf)["day"]
    all_time = {"accountValueHistory": day["accountValueHistory"],
                "pnlHistory": [[1, "0.0"], [2, "7197343.11"]], "vlm": "0"}
    snap = parse_account(NAVIER, us, pf + [["allTime", all_time]])
    assert snap.pnl == pytest.approx(7197343.11)
