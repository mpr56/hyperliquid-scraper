"""Telegram alerts (best effort: never raises)."""
from __future__ import annotations

import logging
from typing import Callable

import requests

from copy_model import CopyEvent
from executor import Fill
from sizing import Skip

log = logging.getLogger("copybot.alerts")
_MAX = 4000


class Alerts:
    def __init__(self, token: str | None, chat_id: str | None, post: Callable = requests.post) -> None:
        self.token = token
        self.chat_id = chat_id
        self.post = post

    def send(self, text: str) -> None:
        log.info("alert: %s", text)
        if not self.token or not self.chat_id:
            return
        if len(text) > _MAX:
            text = text[: _MAX - 3] + "..."
        try:
            r = self.post(
                f"https://api.telegram.org/bot{self.token}/sendMessage",
                json={"chat_id": self.chat_id, "text": text, "disable_web_page_preview": True},
                timeout=5,
            )
            if getattr(r, "status_code", 200) != 200:
                log.warning("telegram returned %s: %s", r.status_code, getattr(r, "text", ""))
        except Exception as e:  # noqa: BLE001 — alerts must never break trading
            log.warning("telegram send failed: %s", e)


def _side(sz: float) -> str:
    return "long" if sz > 0 else "short" if sz < 0 else "flat"


def fmt_event(leader: str, ev: CopyEvent) -> str:
    return (f"[{leader}] {ev.coin} {ev.kind}: {_side(ev.leader_prev)} {abs(ev.leader_prev):g} -> "
            f"{_side(ev.leader_now)} {abs(ev.leader_now):g} | our target {ev.target_before:+.6g} -> "
            f"{ev.target_after:+.6g}")


def fmt_fill(mode: str, f: Fill) -> str:
    verb = "BUY" if f.size > 0 else "SELL"
    return f"[{mode}] {verb} {abs(f.size):g} {f.coin} @ {f.px:g} (${abs(f.size) * f.px:,.2f}, fee ${f.fee:.4f})"


def fmt_skip(s: Skip) -> str:
    return f"skipped {s.coin} {s.delta:+.6g}: {s.reason}"
