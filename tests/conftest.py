from dataclasses import replace

import pytest

from config import load_config
from state import Market


@pytest.fixture
def risk():
    return load_config("config.yaml").risk


@pytest.fixture
def cfg():
    # repo risk settings, but one leader at full allocation and a fixed $200 paper balance, so tests don't
    # change when leaders or the paper balance in config.yaml change
    c = load_config("config.yaml")
    return replace(c, leaders=(replace(c.leaders[0], allocation=1.0),), paper_start_equity=200)


@pytest.fixture
def markets():
    return {
        "BTC": Market("BTC", 5, 50000.0, 2e9, 40, 3e9),
        "ETH": Market("ETH", 4, 3000.0, 1e9, 25, 2e9),
        "HYPE": Market("HYPE", 2, 30.0, 5e8, 10, 5e8),
        "TINY": Market("TINY", 0, 0.01, 1e6, 3, 1e5),
    }


def with_risk(risk, **kw):
    return replace(risk, **kw)
