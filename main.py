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

from alerts import Alerts, fmt_started
from config import Config, load_config, load_secrets, require_live_secrets
from engine import Engine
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
        executor = PaperExecutor(store, cfg.paper_start_equity)
    else:
        require_live_secrets(secrets)
        from executor import build_live_executor

        executor = build_live_executor(cfg, secrets, reader, base_url(cfg), store)
    engine = Engine(cfg, store, reader, executor, alerts, lambda: int(time.time() * 1000))
    return engine, store, alerts


async def run(cfg: Config, once: bool) -> None:
    engine, store, alerts = build(cfg)
    lock = asyncio.Lock()

    async def pass_(trigger: str) -> None:
        async with lock:
            try:
                r = await asyncio.to_thread(engine.run_once, trigger)
                log.info("pass %s fresh=%s events=%d intents=%d fills=%d errors=%d reduce_only=%s", trigger,
                         r.fresh, len(r.events), len(r.intents), len(r.fills), len(r.errors), r.reduce_only)
            except Exception:  # engine already alerted; keep the loop alive
                log.exception("pass %s failed", trigger)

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

    async def poller() -> None:
        while not stop.is_set():
            started = loop.time()
            await pass_("poll")
            try:
                await asyncio.wait_for(stop.wait(),
                                       timeout=next_poll_delay(started, loop.time(), cfg.risk.poll_seconds))
            except asyncio.TimeoutError:
                pass

    async def fill_consumer() -> None:
        while not stop.is_set():
            leader, fill = await fills.get()
            await asyncio.sleep(1)  # coalesce a burst of fills into one pass
            while not fills.empty():
                fills.get_nowait()
            log.info("fill from %s: %s %s %s @ %s", leader, fill.get("dir"), fill.get("sz"), fill.get("coin"),
                     fill.get("px"))
            await pass_("fill")

    async def health() -> None:
        nonlocal watcher
        while not stop.is_set():
            await asyncio.sleep(30)
            if not watcher.alive():
                log.warning("websocket down, reconnecting")
                await asyncio.to_thread(watcher.stop)
                try:
                    watcher = await asyncio.to_thread(new_watcher)
                    alerts.send("🔌 Websocket reconnected (the 60s poll covered the gap)")
                except Exception as e:  # noqa: BLE001
                    log.warning("reconnect failed: %s", e)

    tasks = [asyncio.create_task(t()) for t in (poller, fill_consumer, health)]
    tasks += [asyncio.create_task(t()) for t in extra_tasks(cfg, store, alerts, stop)]
    await stop.wait()
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.to_thread(watcher.stop)
    alerts.send("⏹ Copybot stopped")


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
                alerts.send(build_report(store, yesterday, [l.name for l in cfg.leaders], cfg.mode))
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
