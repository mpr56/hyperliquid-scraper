"""WebSocket subscription to each leader's userFills."""
from __future__ import annotations

import logging
from typing import Callable

from hyperliquid.info import Info

from config import Leader

log = logging.getLogger("copybot.watcher")

FillCallback = Callable[[str, dict], None]


class LeaderWatcher:
    def __init__(self, base_url: str, leaders: tuple[Leader, ...], on_fill: FillCallback,
                 on_snapshot_fill: FillCallback | None = None) -> None:
        self.base_url = base_url
        self.leaders = leaders
        self.on_fill = on_fill
        self.on_snapshot_fill = on_snapshot_fill
        self.info: Info | None = None

    def start(self) -> None:
        # Empty metas: the SDK otherwise makes REST calls *after* starting the socket thread, and if one fails
        # (e.g. a 502) the constructor raises with a live socket we can no longer stop. We only subscribe here.
        self.info = Info(self.base_url, skip_ws=False, meta={"universe": []},
                         spot_meta={"tokens": [], "universe": []})
        for leader in self.leaders:
            self.info.subscribe({"type": "userFills", "user": leader.address},
                                lambda msg, name=leader.name: self.handle_message(name, msg))
        log.info("websocket subscribed to %d leader(s)", len(self.leaders))

    def stop(self) -> None:
        if self.info is not None:
            try:
                self.info.disconnect_websocket()
            except Exception as e:  # noqa: BLE001
                log.debug("disconnect failed: %s", e)
            self.info = None

    def alive(self) -> bool:
        return bool(self.info and self.info.ws_manager and self.info.ws_manager.is_alive())

    def handle_message(self, leader_name: str, msg: dict) -> None:
        data = msg.get("data") or {}
        fills = data.get("fills") or []
        if data.get("isSnapshot"):
            # history sent on subscribe: record only, never a trigger
            if self.on_snapshot_fill:
                for f in fills:
                    self.on_snapshot_fill(leader_name, f)
            return
        for f in fills:
            self.on_fill(leader_name, f)
