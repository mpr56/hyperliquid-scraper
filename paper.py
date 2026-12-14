"""Paper executor: fills at mid plus slippage, charges taker fee, ledger persisted in the store."""
from __future__ import annotations

import json
import time
from typing import Callable

from executor import Fill
from sizing import OrderIntent
from state import Market, Position
from store import Store

_KEY = "paper_ledger"


class PaperExecutor:
    def __init__(self, store: Store, start_equity: float, taker_fee: float = 0.00045,
                 slippage_bps: Callable[[str], float] = lambda coin: 0.0) -> None:
        self.store = store
        self.taker_fee = taker_fee
        self.slippage_bps = slippage_bps  # coin -> bps paid on every fill (buys above mid, sells below)
        raw = store.meta_get(_KEY)
        if raw:
            d = json.loads(raw)
            self.cash: float = d["cash"]
            self.pos: dict[str, dict] = d["pos"]  # coin -> {"szi", "entry"}
            self.stops: dict[str, float] = d["stops"]
            self.marks: dict[str, float] = d["marks"]
        else:
            self.cash, self.pos, self.stops, self.marks = float(start_equity), {}, {}, {}
            self._save()

    def _save(self) -> None:
        self.store.meta_set(_KEY, json.dumps({"cash": self.cash, "pos": self.pos, "stops": self.stops,
                                              "marks": self.marks}))

    def _slipped(self, coin: str, size: float, px: float) -> float:
        bps = self.slippage_bps(coin)
        return px * (1 + bps / 10_000) if size > 0 else px * (1 - bps / 10_000)

    def _fill(self, coin: str, size: float, px: float) -> Fill:
        px = self._slipped(coin, size, px)
        fee = abs(size) * px * self.taker_fee
        self.cash -= fee
        p = self.pos.get(coin)
        szi, entry = (p["szi"], p["entry"]) if p else (0.0, 0.0)
        if szi == 0 or (szi > 0) == (size > 0):  # open / add
            new = szi + size
            entry = (abs(szi) * entry + abs(size) * px) / abs(new)
            self.pos[coin] = {"szi": new, "entry": entry}
        else:  # reduce (possibly through zero)
            closed = min(abs(size), abs(szi))
            self.cash += closed * (px - entry) * (1 if szi > 0 else -1)
            new = szi + size
            if abs(new) < 1e-12:
                self.pos.pop(coin, None)
            elif (new > 0) != (szi > 0):
                self.pos[coin] = {"szi": new, "entry": px}
            else:
                self.pos[coin] = {"szi": new, "entry": entry}
        self.marks.setdefault(coin, px)
        self._save()
        return Fill(coin, size, px, fee, int(time.time() * 1000), None)

    # --- Executor interface ----------------------------------------------
    def positions(self) -> dict[str, Position]:
        out = {}
        for coin, p in self.pos.items():
            mark = self.marks.get(coin, p["entry"])
            out[coin] = Position(coin, p["szi"], p["entry"], p["szi"] * (mark - p["entry"]))
        return out

    def equity(self) -> float:
        return self.cash + sum(p.unrealized_pnl for p in self.positions().values())

    def ensure_leverage(self, coin: str, leverage: int) -> None:
        return None

    def execute(self, intent: OrderIntent, market: Market) -> Fill | None:
        self.marks[intent.coin] = market.mid
        return self._fill(intent.coin, intent.size, market.mid)

    def sync_stop(self, coin: str, position: Position | None, stop_px: float | None, market: Market) -> None:
        if position is None or stop_px is None:
            self.stops.pop(coin, None)
        else:
            self.stops[coin] = stop_px
        self._save()

    def stopped_coins(self, markets: dict[str, Market]) -> set[str]:
        hit = set()
        for coin, stop in list(self.stops.items()):
            p = self.pos.get(coin)
            m = markets.get(coin)
            if p is None:
                self.stops.pop(coin)
                continue
            if m is None:
                continue
            if (p["szi"] < 0 and m.mid >= stop) or (p["szi"] > 0 and m.mid <= stop):
                self._fill(coin, -p["szi"], stop)
                self.stops.pop(coin, None)
                hit.add(coin)
        self._save()
        return hit

    def mark(self, markets: dict[str, Market]) -> None:
        for coin in self.pos:
            if coin in markets:
                self.marks[coin] = markets[coin].mid
        self._save()
