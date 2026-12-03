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


# --- live trading via agent wallet --------------------------------------------------------------
import json  # noqa: E402
import logging  # noqa: E402
import time  # noqa: E402
from typing import Callable  # noqa: E402

from sizing import round_price, round_size  # noqa: E402

log = logging.getLogger("copybot.executor")

_IOC_SLIPPAGE = 0.01
_STOP_SLIPPAGE = 0.10
_STOP_TOLERANCE = 0.001


def _status(resp) -> dict:
    """First order status from an exchange response; raises on a request-level error."""
    if not isinstance(resp, dict) or resp.get("status") != "ok":
        msg = resp.get("response") if isinstance(resp, dict) else resp
        raise RuntimeError(str(msg))
    statuses = resp["response"]["data"]["statuses"]
    return statuses[0] if statuses else {}


def _post_only_rejected(err: str) -> bool:
    e = err.lower()
    return "post only" in e or "immediately matched" in e


class LiveExecutor:
    def __init__(self, exchange, info, reader, account_address: str, maker_timeout_s: int = 20,
                 sleep: Callable[[float], None] = time.sleep,
                 now_ms: Callable[[], int] = lambda: int(time.time() * 1000), store=None) -> None:
        self.store = store
        self.exchange = exchange
        self.info = info
        self.reader = reader
        self.account = account_address
        self.maker_timeout_s = maker_timeout_s
        self.sleep = sleep
        self.now_ms = now_ms
        self.stops: dict[str, tuple[int, float, float]] = {}  # coin -> (oid, sz, trigger px)
        self._last_fill_check = now_ms()
        if store is not None:  # survive restarts: a stop that fired while we were down must still lock its coin
            raw = store.meta_get("live_stops")
            if raw:
                self.stops = {c: (int(v[0]), float(v[1]), float(v[2])) for c, v in json.loads(raw).items()}
            last = store.meta_get("live_fill_check_ms")
            if last:
                self._last_fill_check = int(last)
        for o in info.frontend_open_orders(account_address) or []:
            if o.get("isTrigger") and o.get("reduceOnly") and "stop" in str(o.get("orderType", "")).lower() \
                    and float(o.get("sz") or 0) > 0:  # sz 0 = whole-position stop set by hand, not ours
                self.stops[o["coin"]] = (int(o["oid"]), float(o["sz"]), float(o["triggerPx"]))
        self._persist()

    def _persist(self) -> None:
        if self.store is not None:
            self.store.meta_set("live_stops", json.dumps({c: list(v) for c, v in self.stops.items()}))
            self.store.meta_set("live_fill_check_ms", str(self._last_fill_check))

    # --- reads --------------------------------------------------------------------------------
    def positions(self) -> dict[str, Position]:
        return dict(self.reader.account(self.account).positions)

    def equity(self) -> float:
        return self.reader.account(self.account).equity

    def mark(self, markets: dict[str, Market]) -> None:
        return None

    # --- writes -------------------------------------------------------------------------------
    def ensure_leverage(self, coin: str, leverage: int) -> None:
        resp = self.exchange.update_leverage(leverage, coin, True)
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            raise RuntimeError(f"update_leverage {coin}: {resp}")

    def execute(self, intent: OrderIntent, market: Market) -> Fill | None:
        coin, is_buy = intent.coin, intent.size > 0
        total = abs(intent.size)
        t0 = self.now_ms()
        oids: list[int] = []
        remaining = total

        if intent.reduce_only and intent.reason in ("close", "flip close"):
            pass  # closes go straight to IOC: no maker wait, never stuck behind a post-only rejection
        else:
            bid, ask = self.reader.best_bid_ask(coin)
            px = round_price(bid if is_buy else ask, market.sz_decimals)
            st = _status(self.exchange.order(coin, is_buy, total, px, {"limit": {"tif": "Alo"}},
                                             reduce_only=intent.reduce_only))
            if "error" in st:
                if not _post_only_rejected(st["error"]):
                    raise RuntimeError(st["error"])
            elif "filled" in st:
                oids.append(int(st["filled"]["oid"]))
                remaining = 0.0
            elif "resting" in st:
                oid = int(st["resting"]["oid"])
                oids.append(oid)
                remaining = self._wait_maker(coin, oid, total, t0, oids, market)

        if remaining > 0:
            ioc_px = round_price(market.mid * (1 + _IOC_SLIPPAGE if is_buy else 1 - _IOC_SLIPPAGE),
                                 market.sz_decimals)
            st = _status(self.exchange.order(coin, is_buy, remaining, ioc_px, {"limit": {"tif": "Ioc"}},
                                             reduce_only=intent.reduce_only))
            if "filled" in st:
                oids.append(int(st["filled"]["oid"]))
            elif "error" in st:
                log.warning("IOC %s %s not filled: %s", coin, remaining, st["error"])

        fills = self._fills_for(oids, t0)
        size = sum(float(f["sz"]) for f in fills)
        if size <= 0:
            return None
        vwap = sum(float(f["sz"]) * float(f["px"]) for f in fills) / size
        fee = sum(float(f.get("fee", 0)) for f in fills)
        return Fill(coin, size if is_buy else -size, vwap, fee, self.now_ms(), oids[-1] if oids else None)

    def _wait_maker(self, coin: str, oid: int, total: float, t0: int, oids: list[int], market: Market) -> float:
        """Wait for a resting post-only order; always cancel it if not filled. Returns the unfilled size."""
        done = False
        try:
            for _ in range(self.maker_timeout_s):
                self.sleep(1)
                status = (self.info.query_order_by_oid(self.account, oid).get("order") or {}).get("status")
                if status == "filled":
                    done = True
                    break
                if status not in ("open", None):
                    break
        finally:
            if not done:
                try:
                    self.exchange.cancel(coin, oid)
                except Exception as e:  # noqa: BLE001 — may already be filled/cancelled; checked below
                    log.warning("cancel %s %s failed: %s", coin, oid, e)
        if done:
            return 0.0
        # The order may have filled between the last check and the cancel: ask the exchange, not the fill feed.
        order = self.info.query_order_by_oid(self.account, oid).get("order") or {}
        if order.get("status") == "filled":
            return 0.0
        inner = order.get("order") or {}
        if "sz" in inner:  # unfilled size at cancel time
            return round_size(float(inner["sz"]), market.sz_decimals)
        filled = sum(float(f["sz"]) for f in self._fills_for(oids, t0))
        return round_size(total - filled, market.sz_decimals)

    def _fills_for(self, oids: list[int], since_ms: int) -> list[dict]:
        if not oids:
            return []
        wanted = set(oids)
        return [f for f in self.info.user_fills_by_time(self.account, since_ms - 1000) or []
                if int(f.get("oid", -1)) in wanted]

    def sync_stop(self, coin: str, position: Position | None, stop_px: float | None,
                  market: Market | None) -> None:
        cur = self.stops.get(coin)
        if position is None or stop_px is None or market is None:
            if cur:
                self._cancel_stop(coin, cur[0])
            return
        want_sz = abs(position.szi)
        want_px = round_price(stop_px, market.sz_decimals)
        if cur and abs(cur[1] - want_sz) <= _STOP_TOLERANCE * want_sz and \
                abs(cur[2] - want_px) <= _STOP_TOLERANCE * want_px:
            return
        if cur:
            self._cancel_stop(coin, cur[0])
        is_buy = position.szi < 0
        limit = round_price(want_px * (1 + _STOP_SLIPPAGE if is_buy else 1 - _STOP_SLIPPAGE), market.sz_decimals)
        st = _status(self.exchange.order(coin, is_buy, want_sz, limit,
                                         {"trigger": {"triggerPx": want_px, "isMarket": True, "tpsl": "sl"}},
                                         reduce_only=True))
        if "error" in st:
            raise RuntimeError(f"stop order {coin}: {st['error']}")
        oid = int((st.get("resting") or st.get("filled") or {})["oid"])
        self.stops[coin] = (oid, want_sz, want_px)
        self._persist()

    def _cancel_stop(self, coin: str, oid: int) -> None:
        try:
            self.exchange.cancel(coin, oid)
        except Exception as e:  # noqa: BLE001 — already triggered or gone
            log.info("cancel stop %s %s: %s", coin, oid, e)
        self.stops.pop(coin, None)
        self._persist()

    def stopped_coins(self, markets: dict[str, Market]) -> set[str]:
        now = self.now_ms()
        by_oid = {oid: coin for coin, (oid, _, _) in self.stops.items()}
        hit = set()
        for f in self.info.user_fills_by_time(self.account, self._last_fill_check) or []:
            coin = by_oid.get(int(f.get("oid", -1)))
            if coin:
                hit.add(coin)
        for coin in hit:
            self.stops.pop(coin, None)
        self._last_fill_check = now
        self._persist()
        return hit


def build_live_executor(cfg, secrets, reader, base_url: str, store=None) -> LiveExecutor:
    import eth_account
    from hyperliquid.exchange import Exchange

    wallet = eth_account.Account.from_key(secrets.agent_key)
    exchange = Exchange(wallet, base_url, account_address=secrets.account_address)
    return LiveExecutor(exchange, reader.info, reader, secrets.account_address, cfg.risk.maker_timeout_s,
                        store=store)
