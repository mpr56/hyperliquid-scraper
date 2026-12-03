"""Real orders on Hyperliquid TESTNET. Run: HL_TESTNET_AGENT_KEY=... HL_TESTNET_ACCOUNT=... pytest -m testnet -v"""
import os

import pytest

pytestmark = pytest.mark.testnet

KEY = os.environ.get("HL_TESTNET_AGENT_KEY")
ACCT = os.environ.get("HL_TESTNET_ACCOUNT")


@pytest.mark.skipif(not (KEY and ACCT), reason="HL_TESTNET_AGENT_KEY / HL_TESTNET_ACCOUNT not set")
def test_testnet_open_stop_close():
    import eth_account
    from hyperliquid.exchange import Exchange
    from hyperliquid.info import Info
    from hyperliquid.utils import constants

    from executor import LiveExecutor
    from risk import stop_price
    from sizing import OrderIntent, round_size
    from state import StateReader

    url = constants.TESTNET_API_URL
    info = Info(url, skip_ws=True)
    reader = StateReader(info)
    exchange = Exchange(eth_account.Account.from_key(KEY), url, account_address=ACCT)
    lx = LiveExecutor(exchange, info, reader, ACCT, maker_timeout_s=5)
    eth = reader.markets()["ETH"]
    assert "ETH" not in lx.positions(), "testnet account must start flat in ETH"

    lx.ensure_leverage("ETH", 3)
    size = round_size(11 / eth.mid, eth.sz_decimals) + 10 ** -eth.sz_decimals
    fill = lx.execute(OrderIntent("ETH", size, False, "open"), eth)
    assert fill is not None and fill.size > 0
    pos = lx.positions()["ETH"]
    lx.sync_stop("ETH", pos, stop_price(pos.szi, pos.entry_px, 3, 0.25), eth)
    trig = [o for o in info.frontend_open_orders(ACCT) if o["coin"] == "ETH" and o.get("isTrigger")]
    assert trig, "stop order should be resting"

    close = lx.execute(OrderIntent("ETH", -pos.szi, True, "close"), reader.markets()["ETH"])
    assert close is not None
    assert "ETH" not in lx.positions()
    lx.sync_stop("ETH", None, None, eth)
    trig = [o for o in info.frontend_open_orders(ACCT) if o["coin"] == "ETH" and o.get("isTrigger")]
    assert trig == []
