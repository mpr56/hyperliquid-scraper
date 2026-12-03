from config import Leader
from watcher import LeaderWatcher

NAVIER = "0xd9012a0c82242b04ee09e45e98b24903f982d975"


def _fill(tid):
    return {"coin": "BTC", "px": "52900.0", "sz": "0.5", "side": "A", "time": 1796297000000, "startPosition": "-69.2",
            "dir": "Open Short", "closedPnl": "0.0", "hash": "0xab", "oid": 1, "crossed": True, "fee": "1.0",
            "tid": tid, "feeToken": "USDC"}


def _watcher(got):
    return LeaderWatcher("https://api.hyperliquid.xyz", (Leader("navier", NAVIER, 1.0),),
                         on_fill=lambda leader, fill: got.append((leader, fill["tid"])),
                         on_snapshot_fill=lambda leader, fill: got.append(("snapshot", fill["tid"])))


def test_snapshot_message_not_forwarded():
    got = []
    msg = {"channel": "userFills", "data": {"isSnapshot": True, "user": NAVIER, "fills": [_fill(1), _fill(2)]}}
    _watcher(got).handle_message("navier", msg)
    assert got == [("snapshot", 1), ("snapshot", 2)]


def test_fill_message_forwarded_per_fill():
    got = []
    msg = {"channel": "userFills", "data": {"user": NAVIER, "fills": [_fill(3), _fill(4)]}}
    _watcher(got).handle_message("navier", msg)
    assert got == [("navier", 3), ("navier", 4)]
