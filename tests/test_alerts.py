from alerts import (Alerts, Move, Outcome, fmt_baseline, fmt_fill, fmt_moves, fmt_started, num, short_error, usd,
                    usd_short)
from hyperliquid.utils.error import ClientError, ServerError
from copy_model import CopyEvent
from executor import Fill
from sizing import Skip


class FakeResp:
    status_code = 200
    text = "ok"


def test_send_posts_payload():
    calls = []

    def post(url, json=None, timeout=None):
        calls.append((url, json, timeout))
        return FakeResp()

    Alerts("TOKEN", "42", post=post).send("hello")
    url, payload, timeout = calls[0]
    assert url == "https://api.telegram.org/botTOKEN/sendMessage"
    assert payload == {"chat_id": "42", "text": "hello", "disable_web_page_preview": True}
    assert timeout == 5


def test_send_truncates_long_text():
    calls = []
    Alerts("T", "1", post=lambda url, json=None, timeout=None: calls.append(json) or FakeResp()).send("x" * 5000)
    assert len(calls[0]["text"]) <= 4000


def test_send_swallows_errors_retries_once_and_hides_token(caplog):
    calls, sleeps = [], []

    def post(url, **k):
        calls.append(url)
        raise ConnectionError(f"Max retries exceeded with url: {url}")

    Alerts("SECRET123", "42", post=post, sleep=sleeps.append).send("hello")  # must not raise
    assert len(calls) == 2 and sleeps == [2]
    assert "SECRET123" not in caplog.text and "<token>" in caplog.text


def test_send_retry_succeeds():
    calls = []

    def post(url, **k):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("blip")
        return FakeResp()

    Alerts("T", "1", post=post, sleep=lambda s: None).send("hello")
    assert len(calls) == 2


def test_no_token_noop():
    calls = []
    Alerts(None, None, post=lambda *a, **k: calls.append(1)).send("hello")
    assert calls == []


def test_num_formats():
    assert [num(x) for x in (2.00635, 41.751, 117602, 2102399, 8, 0.00209, 1000)] == \
        ["2.006", "41.75", "117,602", "2.10M", "8", "0.00209", "1,000"]


def test_usd_short():
    assert [usd_short(x) for x in (6591.08, 48273, 575_000, 2_400_000, 950.4)] == \
        ["$6.6k", "$48k", "$575k", "$2.4M", "$950"]


def test_money_never_shows_1000k():
    # rounding up to the next unit must switch the unit: "$1.0M", not "$1000k"
    assert [usd_short(x) for x in (999_600, 1_000_400, 9_960, 9_940, 999.6)] == \
        ["$1.0M", "$1.0M", "$10k", "$9.9k", "$1.0k"]
    assert [usd(x) for x in (999_600, 9_999.996, 9_999.99)] == ["$1.0M", "$10k", "$9,999.99"]
    assert num(999_999.6) == "1.00M"


def test_short_error_drops_html():
    page = "<html>\r\n<head><title>502 Bad Gateway</title></head>\r\n<body><h1>502 Bad Gateway</h1></body></html>"
    assert short_error(ServerError(502, page)) == "HTTP 502 Bad Gateway"
    assert short_error(ClientError(429, None, "rate limited", {})) == "HTTP 429 rate limited"
    assert short_error(ConnectionError("Max retries\n exceeded")) == "ConnectionError: Max retries exceeded"


def _move(kind, prev, now, before=0.0, after=0.0, leader="ferall", equity=240_000):
    return Move(leader, CopyEvent("BTC", kind, prev, now, before, after), equity)


def test_copied_add_is_one_readable_message():
    o = Outcome(before=0.0, fill=Fill("BTC", 0.00209, 48273.0, 0.045, 1, None))
    text = fmt_moves([_move("add", 2.00635, 3.0)], o, 48273.0, "paper", balance=1000.43)
    assert text == ("🟢 ferall added to BTC long\n"
                    "Him: 2.006 → 3 BTC (+$48k, 20% of his account)\n"
                    "You: bought 0.00209 BTC @ $48,273 = $100.89\n"
                    "Paper balance: $1,000.43")


def test_close_of_short_is_red_and_bought():
    o = Outcome(before=-0.21, fill=Fill("BTC", 0.21, 3012.0, 0.3, 1, None))
    text = fmt_moves([_move("close", -12.5, 0.0, -0.21, 0.0, leader="navier")], o, 3012.0, "live", balance=1014.1)
    assert text.splitlines() == ["🔴 navier closed BTC short", "Him: 12.5 BTC → flat",
                                 "His copy: +0.21 BTC, closed",
                                 "You: bought 0.21 BTC @ $3,012 = $632.52", "Balance: $1,014.10"]


def test_thin_market_skip_is_grey_not_copied():
    o = Outcome(notes=["market too thin ($1M open interest, minimum $2M)"])
    text = fmt_moves([_move("add", 2102399, 3e6)], o, 0.0097, "paper")
    assert text.splitlines()[0] == "⚪ ferall added to BTC long (not copied)"
    assert text.splitlines()[-1] == "You: skipped, market too thin ($1M open interest, minimum $2M)"


def test_below_min_and_trim_wording():
    o = Outcome(skip=Skip("BTC", "below_min", 0.0001))
    text = fmt_moves([_move("trim", 3.0, 2.4, 0.001, 0.0008)], o, 48000.0, "paper")
    assert text.splitlines() == ["⚪ ferall trimmed BTC long by 20% (not copied)", "Him: 3 → 2.4 BTC",
                                 "His copy: -0.0002 BTC long",
                                 "You: skipped, the order would be $4.80 (minimum $10)"]


def test_tracker_mode_has_no_you_line():
    text = fmt_moves([_move("open", 0.0, -5.0)], None, 50000.0, "tracker")
    assert text.splitlines() == ["🟢 ferall opened BTC short", "Him: flat → 5 BTC (+$250k, 104% of his account)"]


def test_lone_fill_and_start_and_baseline():
    assert fmt_fill("paper", Fill("ETH", -0.01, 3000.0, 0.01, 1, None), 0.05, 990.0) == \
        "🔁 ETH rebalanced: sold 0.01 ETH @ $3,000 = $30.00\nPaper balance: $990.00"
    assert fmt_started("paper", "mainnet", [("navier", 0.5), ("ferall", 0.5)], 1000.0) == \
        "▶️ Copybot started (paper, $1,000.00)\nFollowing: navier 50%, ferall 50%"
    assert fmt_baseline("ferall", {"BTC": 2.00635, "HYPE": -1000, "ZEC": 8, "XMR": -41.751}, "paper") == (
        "👀 Watching ferall: ignoring his 4 current positions\n"
        "BTC long 2.006 · HYPE short 1,000 · XMR short 41.75\n"
        "ZEC long 8\n"
        "Only his moves from now on get copied.")


def test_open_against_another_leader_is_green_with_net_line():
    # review test 6: ferall opens long while we're net short on navier's copy -> green, "bought", Net line
    o = Outcome(before=-0.0091, fill=Fill("BTC", 0.00211, 47184.0, 0.04, 1, None))
    mv = _move("open", 0.0, 1.0, 0.0, 0.00211, equity=250_000)
    text = fmt_moves([mv], o, 47184.0, "paper", balance=1025.97, others={"navier": -0.0091})
    assert text.splitlines() == ["🟢 ferall opened BTC long",
                                 "Him: flat → 1 BTC (+$47k, 19% of his account)",
                                 "His copy: +0.00211 BTC long",
                                 "You: bought 0.00211 BTC @ $47,184 = $99.56",
                                 "Net BTC: short 0.0091 → short 0.00699 (offsets navier)",
                                 "Paper balance: $1,025.97"]


def test_net_line_when_nothing_traded_and_moves_in_same_direction():
    o = Outcome(before=-0.0091, skip=Skip("BTC", "below_min", -0.0001))
    text = fmt_moves([_move("add", -1.0, -1.05, -0.002, -0.0021)], o, 50000.0, "paper", others={"navier": -0.0091})
    assert text.splitlines()[-1] == "Net BTC: short 0.0091, unchanged (adds to navier)"


def test_no_net_line_without_other_holders():
    o = Outcome(before=0.0, fill=Fill("BTC", 0.002, 50000.0, 0.04, 1, None))
    text = fmt_moves([_move("open", 0.0, 1.0, 0.0, 0.002)], o, 50000.0, "paper", others={"navier": 0.0})
    assert not any(l.startswith("Net") for l in text.splitlines())


def test_his_copy_line_for_a_flip():
    o = Outcome(before=-0.003, fill=Fill("BTC", 0.005, 50000.0, 0.1, 1, None))
    text = fmt_moves([_move("flip", -1.5, 1.0, -0.003, 0.002)], o, 50000.0, "paper")
    assert text.splitlines()[0] == "🟢 ferall flipped BTC short → long"
    assert "His copy: short 0.003 → long 0.002 BTC" in text.splitlines()
