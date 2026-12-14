"""Per-leader virtual books ("sleeves") for the daily report.

Each leader's sleeve holds exactly his copy targets from the copy model, traded at mid with no fees, caps,
netting or rounding: what copying exactly the moves we saw from him would have made at our scale.
Comparing it with his own PnL shows how well the copy tracks him; comparing it with your account shows
what the caps, minimums and fees cost.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from state import Market


@dataclass
class Book:
    realized: float = 0.0
    pos: dict[str, list[float]] = field(default_factory=dict)  # coin -> [size, avg entry]

    def to_json(self) -> dict:
        return {"realized": self.realized, "pos": self.pos}

    @classmethod
    def from_json(cls, d: dict) -> "Book":
        return cls(float(d.get("realized", 0.0)), {c: [float(s), float(e)] for c, (s, e) in d.get("pos", {}).items()})


def trade_to(book: Book, coin: str, size: float, px: float) -> None:
    """Move the book's position in `coin` to `size` at `px`, realising PnL on the part that is reduced."""
    sz, entry = book.pos.get(coin, [0.0, 0.0])
    delta = size - sz
    if abs(delta) < 1e-15:
        return
    if sz == 0 or (sz > 0) == (delta > 0):  # open / add
        entry = (abs(sz) * entry + abs(delta) * px) / abs(size)
    else:  # reduce, possibly through zero
        closed = min(abs(delta), abs(sz))
        book.realized += closed * (px - entry) * (1 if sz > 0 else -1)
        if (size > 0) != (sz > 0) and size != 0:
            entry = px
    if abs(size) < 1e-15:
        book.pos.pop(coin, None)
    else:
        book.pos[coin] = [size, entry]


def sync(book: Book, targets: dict[str, float], markets: dict[str, Market]) -> None:
    """Trade the book to `targets` at current mids. Coins with no market data wait for the next pass."""
    for coin in sorted(set(book.pos) | set(targets)):
        want = float(targets.get(coin, 0.0))
        have = book.pos.get(coin, [0.0, 0.0])[0]
        if abs(want - have) > 1e-15 and coin in markets:
            trade_to(book, coin, want, markets[coin].mid)


def pnl(book: Book, markets: dict[str, Market]) -> float:
    """Realised plus unrealised at current mids (a coin with no market data is marked at its entry)."""
    upnl = sum(sz * ((markets[c].mid if c in markets else entry) - entry) for c, (sz, entry) in book.pos.items())
    return book.realized + upnl
