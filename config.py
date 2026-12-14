"""Load config.yaml and .env secrets."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Literal, Mapping

import yaml

_ADDR = re.compile(r"^0x[0-9a-fA-F]{40}$")


@dataclass(frozen=True)
class Leader:
    name: str
    address: str
    allocation: float


@dataclass(frozen=True)
class RiskConfig:
    scale: float
    max_leverage: int
    max_total_exposure: float
    max_position_share: float | None
    min_order_usd: float
    own_stop_loss: float
    daily_loss_kill: float
    min_open_interest_usd: float
    coin_blocklist: tuple[str, ...]
    coin_allowlist: tuple[str, ...]
    maker_timeout_s: int
    max_lag_seconds: int
    poll_seconds: int
    kill_switch: bool
    fill_settle_seconds: float = 15.0      # after a leader fill, wait until he's been quiet this long...
    fill_settle_max_seconds: float = 45.0  # ...but no longer than this, then trade the total once
    max_leader_exposure: float | None = None       # x that leader's slice of your equity; None = off
    max_order_share_of_volume: float | None = None  # skip an increase bigger than this share of 24h volume
    paper_slippage_bps: dict[str, float] = field(default_factory=dict)  # coin -> bps, plus "default"

    def slippage_bps(self, coin: str) -> float:
        return float(self.paper_slippage_bps.get(coin, self.paper_slippage_bps.get("default", 0.0)))


@dataclass(frozen=True)
class Config:
    mode: Literal["tracker", "paper", "live"]
    network: Literal["mainnet", "testnet"]
    leaders: tuple[Leader, ...]
    risk: RiskConfig
    paper_start_equity: float
    db_path: str
    kill_file: str


@dataclass(frozen=True)
class Secrets:
    agent_key: str | None
    account_address: str | None
    telegram_token: str | None
    telegram_chat_id: str | None


def _risk(r: dict) -> RiskConfig:
    share = r.get("max_position_share")
    return RiskConfig(
        scale=float(r["scale"]),
        max_leverage=int(r["max_leverage"]),
        max_total_exposure=float(r["max_total_exposure"]),
        max_position_share=None if share is None else float(share),
        min_order_usd=float(r["min_order_usd"]),
        own_stop_loss=float(r["own_stop_loss"]),
        daily_loss_kill=float(r["daily_loss_kill"]),
        min_open_interest_usd=float(r["min_open_interest_usd"]),
        coin_blocklist=tuple(r.get("coin_blocklist") or ()),
        coin_allowlist=tuple(r.get("coin_allowlist") or ()),
        maker_timeout_s=int(r["maker_timeout_s"]),
        max_lag_seconds=int(r["max_lag_seconds"]),
        poll_seconds=int(r["poll_seconds"]),
        kill_switch=bool(r.get("kill_switch", False)),
        fill_settle_seconds=float(r.get("fill_settle_seconds", 15)),
        fill_settle_max_seconds=float(r.get("fill_settle_max_seconds", 45)),
        max_leader_exposure=_opt_float(r.get("max_leader_exposure")),
        max_order_share_of_volume=_opt_float(r.get("max_order_share_of_volume")),
        paper_slippage_bps={str(k): float(v) for k, v in (r.get("paper_slippage_bps") or {}).items()},
    )


def _opt_float(v) -> float | None:
    return None if v is None else float(v)


def load_config(path: str) -> Config:
    with open(path) as f:
        d = yaml.safe_load(f)
    mode = d.get("mode")
    if mode not in ("tracker", "paper", "live"):
        raise ValueError(f"mode must be tracker, paper or live, got {mode!r}")
    network = d.get("network", "mainnet")
    if network not in ("mainnet", "testnet"):
        raise ValueError(f"network must be mainnet or testnet, got {network!r}")
    leaders = []
    for l in d.get("leaders") or []:
        addr = str(l["address"])
        if not _ADDR.match(addr):
            raise ValueError(f"leader {l.get('name')!r} has invalid address {addr!r}")
        alloc = float(l.get("allocation", 1.0))
        if not 0 < alloc <= 1:
            raise ValueError(f"leader {l.get('name')!r} allocation must be in (0, 1]")
        leaders.append(Leader(name=str(l["name"]), address=addr.lower(), allocation=alloc))
    if not leaders:
        raise ValueError("at least one leader is required")
    if sum(l.allocation for l in leaders) > 1 + 1e-9:
        raise ValueError("leader allocations sum to more than 1")
    risk = _risk(d["risk"])
    # polls pause while fills settle; a settle longer than this could push a pass past max_lag (-> "stale")
    if not 0 <= risk.fill_settle_seconds <= risk.fill_settle_max_seconds < risk.max_lag_seconds - risk.poll_seconds:
        raise ValueError("need 0 <= fill_settle_seconds <= fill_settle_max_seconds < max_lag_seconds - poll_seconds")
    return Config(
        mode=mode,
        network=network,
        leaders=tuple(leaders),
        risk=risk,
        paper_start_equity=float(d.get("paper_start_equity", 200)),
        db_path=str(d.get("db_path", "copybot.db")),
        kill_file=str(d.get("kill_file", "KILL")),
    )


def load_secrets(env: Mapping[str, str] = os.environ) -> Secrets:
    def get(k: str) -> str | None:
        v = env.get(k)
        return v or None

    return Secrets(
        agent_key=get("HL_AGENT_KEY"),
        account_address=get("HL_ACCOUNT_ADDRESS"),
        telegram_token=get("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=get("TELEGRAM_CHAT_ID"),
    )


def require_live_secrets(s: Secrets) -> None:
    missing = [n for n, v in (("HL_AGENT_KEY", s.agent_key), ("HL_ACCOUNT_ADDRESS", s.account_address)) if not v]
    if missing:
        raise ValueError(f"live mode needs {', '.join(missing)} in .env")
