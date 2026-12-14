import pytest
import yaml

from config import load_config, load_secrets, require_live_secrets

NAVIER = "0xd9012a0c82242b04ee09e45e98b24903f982d975"


def _write(tmp_path, **overrides):
    with open("config.yaml") as f:
        data = yaml.safe_load(f)
    data.update(overrides)
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(data))
    return str(p)


def test_settle_window_must_fit_inside_max_lag(tmp_path):
    import yaml

    with open("config.yaml") as f:
        d = yaml.safe_load(f)
    assert load_config("config.yaml").risk.fill_settle_max_seconds == 45
    d["risk"]["fill_settle_max_seconds"] = 60  # 60 + a 60s poll gap could reach max_lag (120s)
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(d))
    with pytest.raises(ValueError, match="fill_settle"):
        load_config(str(p))


def test_load_repo_config_defaults():
    cfg = load_config("config.yaml")
    assert cfg.mode == "paper"
    assert cfg.network == "mainnet"
    assert cfg.risk.max_leverage == 3
    assert cfg.risk.max_position_share == 0.3
    assert cfg.risk.max_leader_exposure == 1.0
    assert cfg.risk.min_open_interest_usd == 2_000_000
    assert cfg.risk.max_order_share_of_volume == 0.001
    assert cfg.risk.slippage_bps("BTC") == 3 and cfg.risk.slippage_bps("XMR") == 15
    assert not hasattr(cfg.risk, "drift_threshold")
    assert cfg.risk.min_order_usd == 10
    assert cfg.risk.max_lag_seconds == 120
    assert cfg.paper_start_equity == 1000
    assert [(l.name, l.address, l.allocation) for l in cfg.leaders] == [
        ("navier", NAVIER, 0.5),
        ("ferall", "0xf83858e57d9f804f5ca1603bce82558119aeac7b", 0.5),
    ]


def test_bad_mode_rejected(tmp_path):
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, mode="yolo"))


def test_bad_address_rejected(tmp_path):
    leaders = [{"name": "x", "address": "0x123", "allocation": 1.0}]
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, leaders=leaders))


def test_allocations_over_one_rejected(tmp_path):
    leaders = [
        {"name": "a", "address": NAVIER, "allocation": 0.7},
        {"name": "b", "address": "0x" + "1" * 40, "allocation": 0.5},
    ]
    with pytest.raises(ValueError):
        load_config(_write(tmp_path, leaders=leaders))


def test_secrets_from_env():
    s = load_secrets({"HL_AGENT_KEY": "0xabc"})
    assert s.agent_key == "0xabc"
    assert s.account_address is None
    assert s.telegram_token is None
    assert s.telegram_chat_id is None
    with pytest.raises(ValueError):
        require_live_secrets(s)
