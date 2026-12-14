"""Entry point: python main.py [--config config.yaml] [--once]"""
from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import time
from datetime import datetime, timedelta, timezone

from dotenv import load_dotenv
from hyperliquid.info import Info
from hyperliquid.utils import constants

from alerts import Alerts, fmt_started, short_error
from config import Config, load_config, load_secrets, require_live_secrets
from engine import Engine, ReadError
from paper import PaperExecutor
from report import build_report
from state import StateReader
from store import Store
from watcher import LeaderWatcher

log = logging.getLogger("copybot")


def base_url(cfg: Config) -> str:
    return constants.TESTNET_API_URL if cfg.network == "testnet" else constants.MAINNET_API_URL


def build(cfg: Config):
    secrets = load_secrets()
    store = Store(cfg.db_path)
    store.claim_mode(cfg.mode)
    alerts = Alerts(secrets.telegram_token, secrets.telegram_chat_id)
    reader = StateReader(Info(base_url(cfg), skip_ws=True))
    if cfg.mode == "tracker":
        executor = None
    elif cfg.mode == "paper":
        executor = PaperExecutor(store, cfg.paper_start_equity, slippage_bps=cfg.risk.slippage_bps)
    else:
        require_live_secrets(secrets)
        from executor import build_live_executor

        executor = build_live_executor(cfg, secrets, reader, base_url(cfg), store)
    engine = Engine(cfg, store, reader, executor, alerts, lambda: int(time.time() * 1000))
    return engine, store, alerts


async def run(cfg: Config, once: bool) -> None:
    engine, store, alerts = build(cfg)
    lock = asyncio.Lock()
    # one failed read is usually a blip (e.g. a 502): retry fast, and only alert if it keeps failing
    api_down = Outage(alerts.send, after_fails=3)

    async def pass_(trigger: str) -> bool:
        """Run one pass. False if reading Hyperliquid failed (worth a quick retry)."""
        async with lock:
            try:
                r = await asyncio.to_thread(engine.run_once, trigger)
            except ReadError as e:
                log.warning("pass %s: reading Hyperliquid failed: %s", trigger, e)
                api_down.failed(time.monotonic(), f"⚠️ Can't reach Hyperliquid ({e}). Retrying every few "
                                                  "seconds; nothing gets copied until it's back")
                return False
            except Exception:  # engine already alerted; keep the loop alive
                log.exception("pass %s failed", trigger)
                return True
            api_down.ok("✅ Hyperliquid is reachable again")
            log.info("pass %s fresh=%s events=%d intents=%d fills=%d errors=%d reduce_only=%s", trigger,
                     r.fresh, len(r.events), len(r.intents), len(r.fills), len(r.errors), r.reduce_only)
            return True

    if once:
        await pass_("once")
        return

    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    fills: asyncio.Queue = asyncio.Queue()

    def on_fill(leader: str, fill: dict) -> None:  # websocket thread
        store.record_leader_fill(leader, fill)
        loop.call_soon_threadsafe(fills.put_nowait, (leader, fill))

    def on_snapshot_fill(leader: str, fill: dict) -> None:
        store.record_leader_fill(leader, fill)

    def new_watcher() -> LeaderWatcher:
        w = LeaderWatcher(base_url(cfg), cfg.leaders, on_fill, on_snapshot_fill)
        w.start()
        return w

    watcher = await asyncio.to_thread(new_watcher)
    alerts.send(fmt_started(cfg.mode, cfg.network, [(l.name, l.allocation) for l in cfg.leaders],
                            await asyncio.to_thread(start_equity, engine)))

    settling = False  # a leader is mid-burst: polls wait, so the burst becomes one order

    async def poller() -> None:
        while not stop.is_set():
            started = loop.time()
            ok = True
            if settling:
                log.info("poll skipped: waiting for leader fills to settle")
            else:
                ok = await pass_("poll")
            delay = (next_poll_delay(started, loop.time(), cfg.risk.poll_seconds) if ok
                     else retry_delay(api_down.fails, cfg.risk.poll_seconds))
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    async def fill_consumer() -> None:
        nonlocal settling
        while not stop.is_set():
            leader, fill = await fills.get()
            settling = True
            try:
                log.info("fill from %s: %s %s %s @ %s; waiting for more", leader, fill.get("dir"), fill.get("sz"),
                         fill.get("coin"), fill.get("px"))
                started = loop.time()
                n = 1 + await settle_fills(fills, cfg.risk.fill_settle_seconds, cfg.risk.fill_settle_max_seconds,
                                           loop.time)
                log.info("%d leader fill(s) settled after %.0fs", n, loop.time() - started)
                while not await pass_("fill"):
                    await asyncio.sleep(retry_delay(api_down.fails, cfg.risk.poll_seconds))
            finally:
                settling = False

    # Hyperliquid closes websockets every few hours ("Expired") and on network blips; reconnecting is routine,
    # and the 60s poll covers any gap. Only a feed that stays down is worth a message.
    feed_down = Outage(alerts.send, after_seconds=300)

    async def health() -> None:
        nonlocal watcher
        while not stop.is_set():
            await asyncio.sleep(10)
            if watcher.alive():
                continue
            log.warning("websocket down, reconnecting")
            await asyncio.to_thread(watcher.stop)
            try:
                watcher = await asyncio.to_thread(new_watcher)
                feed_down.ok("🔌 Live feed is back")
            except Exception as e:  # noqa: BLE001
                log.warning("reconnect failed: %s", short_error(e))
                feed_down.failed(time.monotonic(), f"🔌 Live feed has been down for 5+ min ({short_error(e)}). "
                                                   "The 60s check still copies moves, just slower")

    tasks = [asyncio.create_task(t()) for t in (poller, fill_consumer, health)]
    tasks += [asyncio.create_task(t()) for t in extra_tasks(cfg, store, alerts, stop)]
    await stop.wait()
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.to_thread(watcher.stop)
    alerts.send("⏹ Copybot stopped")


class Outage:
    """Alert once when a problem has failed `after_fails` times and lasted `after_seconds`; say so when it clears."""

    def __init__(self, send, after_fails: int = 1, after_seconds: float = 0.0) -> None:
        self.send = send
        self.after_fails = after_fails
        self.after_seconds = after_seconds
        self.fails = 0
        self.since: float | None = None
        self.alerted = False

    def failed(self, now: float, text: str) -> None:
        self.fails += 1
        if self.since is None:
            self.since = now
        if not self.alerted and self.fails >= self.after_fails and now - self.since >= self.after_seconds:
            self.alerted = True
            self.send(text)

    def ok(self, text: str) -> None:
        if self.alerted:
            self.send(text)
        self.fails, self.since, self.alerted = 0, None, False


def retry_delay(fails: int, poll_seconds: float) -> float:
    """After a failed read: 5s, 10s, 20s ... up to the normal poll interval."""
    return min(5.0 * 2 ** max(0, fails - 1), float(poll_seconds))


async def settle_fills(queue: asyncio.Queue, quiet: float, max_wait: float, clock) -> int:
    """Drain more leader fills until none arrive for `quiet` seconds or `max_wait` passed. Returns how many."""
    start, n = clock(), 0
    while True:
        remaining = min(quiet, start + max_wait - clock())
        if remaining <= 0:
            return n
        try:
            await asyncio.wait_for(queue.get(), timeout=remaining)
            n += 1
        except asyncio.TimeoutError:
            return n


def start_equity(engine: Engine) -> float | None:
    if engine.executor is None:
        return None
    try:
        return engine.executor.equity()
    except Exception as e:  # noqa: BLE001 — the start message must not stop the bot
        log.warning("equity for start message failed: %s", e)
        return None


def next_poll_delay(started: float, now: float, interval: float) -> float:
    """Polls run start-to-start, so slow passes don't stretch the gap past max_lag_seconds."""
    return max(0.0, interval - (now - started))


def seconds_until_next_report(now: datetime) -> float:
    """Seconds until the next 00:05 UTC."""
    target = now.replace(hour=0, minute=5, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def extra_tasks(cfg: Config, store: Store, alerts: Alerts, stop: asyncio.Event) -> list:
    async def daily_report() -> None:
        while not stop.is_set():
            await asyncio.sleep(seconds_until_next_report(datetime.now(timezone.utc)))
            yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
            try:
                alerts.send(build_report(store, yesterday, [(l.name, l.allocation) for l in cfg.leaders], cfg.mode))
            except Exception:  # noqa: BLE001
                log.exception("daily report failed")

    return [daily_report]


def main() -> None:
    ap = argparse.ArgumentParser(description="Hyperliquid copy bot")
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--once", action="store_true", help="run one pass and exit")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    load_dotenv()
    asyncio.run(run(load_config(args.config), args.once))


if __name__ == "__main__":
    main()
