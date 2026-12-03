"""Executor interface shared by paper and live trading."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from sizing import OrderIntent
from state import Market, Position


@dataclass(frozen=True)
class Fill:
    coin: str
    size: float  # signed
    px: float
    fee: float
    time_ms: int
    oid: int | None


class Executor(Protocol):
    def positions(self) -> dict[str, Position]: ...
    def equity(self) -> float: ...
    def ensure_leverage(self, coin: str, leverage: int) -> None: ...
    def execute(self, intent: OrderIntent, market: Market) -> Fill | None: ...
    def sync_stop(self, coin: str, position: Position | None, stop_px: float | None, market: Market) -> None: ...
    def stopped_coins(self, markets: dict[str, Market]) -> set[str]: ...
    def mark(self, markets: dict[str, Market]) -> None: ...
