from alerts import Alerts, fmt_event, fmt_fill, fmt_skip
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


def test_send_swallows_errors():
    def post(*a, **k):
        raise ConnectionError("down")

    Alerts("TOKEN", "42", post=post).send("hello")  # must not raise


def test_no_token_noop():
    calls = []
    Alerts(None, None, post=lambda *a, **k: calls.append(1)).send("hello")
    assert calls == []


def test_fmt_event_mentions_coin_and_kind():
    text = fmt_event("navier", CopyEvent("BTC", "add", -69.2, -79.2, 0, -0.0005))
    assert "BTC" in text and "add" in text and "navier" in text


def test_fmt_fill_and_skip():
    assert "BTC" in fmt_fill("paper", Fill("BTC", -0.003, 53000, 0.07, 1, None))
    assert "below_min" in fmt_skip(Skip("HYPE", "below_min", -0.1))
