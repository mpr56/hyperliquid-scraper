"""Read account and market state from Hyperliquid."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Position:
    coin: str
    szi: float  # signed size: + long, - short
    entry_px: float
    unrealized_pnl: float


@dataclass(frozen=True)
class AccountSnapshot:
    address: str
    equity: float
    positions: dict[str, Position] = field(default_factory=dict)
    time_ms: int = 0
    pnl: float | None = None  # all-time PnL: unlike equity, deposits and withdrawals don't move it

    def sizes(self) -> dict[str, float]:
        return {c: p.szi for c, p in self.positions.items() if p.szi != 0}


@dataclass(frozen=True)
class Market:
    coin: str
    sz_decimals: int
    mid: float
    open_interest_usd: float
    max_leverage: int
    day_volume_usd: float


def _portfolio_equity(portfolio: list) -> float:
    series = dict(portfolio)
    hist = series["day"]["accountValueHistory"]
    if not hist:
        raise ValueError("portfolio has no accountValueHistory")
    return float(hist[-1][1])


def _portfolio_pnl(portfolio: list) -> float | None:
    # Every window's pnlHistory starts at 0 at the window's start, and "day" is a rolling 24h window, so only
    # "allTime" can be compared between two passes.
    hist = (dict(portfolio).get("allTime") or {}).get("pnlHistory") or []
    return float(hist[-1][1]) if hist else None


def parse_account(address: str, user_state: dict, portfolio: list) -> AccountSnapshot:
    positions: dict[str, Position] = {}
    for ap in user_state.get("assetPositions", []):
        p = ap["position"]
        szi = float(p["szi"])
        if szi == 0:
            continue
        positions[p["coin"]] = Position(
            coin=p["coin"],
            szi=szi,
            entry_px=float(p.get("entryPx") or 0),
            unrealized_pnl=float(p.get("unrealizedPnl") or 0),
        )
    return AccountSnapshot(
        address=address,
        equity=_portfolio_equity(portfolio),
        positions=positions,
        time_ms=int(user_state.get("time", 0)),
        pnl=_portfolio_pnl(portfolio),
    )


def parse_markets(meta_and_ctxs: list) -> dict[str, Market]:
    meta, ctxs = meta_and_ctxs
    out: dict[str, Market] = {}
    for asset, ctx in zip(meta["universe"], ctxs):
        if asset.get("isDelisted"):
            continue
        mid_raw = ctx.get("midPx") or ctx.get("markPx")
        if not mid_raw:
            continue
        mark = float(ctx.get("markPx") or mid_raw)
        out[asset["name"]] = Market(
            coin=asset["name"],
            sz_decimals=int(asset["szDecimals"]),
            mid=float(mid_raw),
            open_interest_usd=float(ctx.get("openInterest") or 0) * mark,
            max_leverage=int(asset.get("maxLeverage", 1)),
            day_volume_usd=float(ctx.get("dayNtlVlm") or 0),
        )
    return out


class StateReader:
    def __init__(self, info) -> None:
        self.info = info

    def account(self, address: str) -> AccountSnapshot:
        return parse_account(address, self.info.user_state(address), self.info.portfolio(address))

    def markets(self) -> dict[str, Market]:
        return parse_markets(self.info.meta_and_asset_ctxs())

    def best_bid_ask(self, coin: str) -> tuple[float, float]:
        book = self.info.l2_snapshot(coin)
        bids, asks = book["levels"]
        return float(bids[0]["px"]), float(asks[0]["px"])
