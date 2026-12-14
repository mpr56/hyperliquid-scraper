"""Record real Hyperliquid responses for Navier into tests/fixtures/ (used by unit tests)."""
import json
import os

from hyperliquid.info import Info
from hyperliquid.utils import constants

NAVIER = "0xd9012a0c82242b04ee09e45e98b24903f982d975"
KEEP = {"BTC", "ETH", "HYPE"}
OUT = os.path.join(os.path.dirname(__file__), "..", "tests", "fixtures")


def main() -> None:
    info = Info(constants.MAINNET_API_URL, skip_ws=True)
    user_state = info.user_state(NAVIER)
    portfolio = info.portfolio(NAVIER)
    meta, ctxs = info.meta_and_asset_ctxs()
    universe, kept_ctx = [], []
    low_oi_added = False
    for asset, ctx in zip(meta["universe"], ctxs):
        oi_usd = float(ctx["openInterest"]) * float(ctx["markPx"])
        is_low = not asset.get("isDelisted") and 0 < oi_usd < 50e6 and ctx.get("midPx")
        if asset["name"] in KEEP or (is_low and not low_oi_added):
            low_oi_added = low_oi_added or asset["name"] not in KEEP
            universe.append(asset)
            kept_ctx.append(ctx)
    # portfolio: keep only the "day" (equity) and "allTime" (PnL) series to keep the fixture small
    portfolio = [p for p in portfolio if p[0] in ("day", "allTime")]
    for name, data in (
        ("navier_user_state", user_state),
        ("navier_portfolio", portfolio),
        ("meta_and_asset_ctxs", [{"universe": universe}, kept_ctx]),
    ):
        with open(os.path.join(OUT, f"{name}.json"), "w") as f:
            json.dump(data, f, indent=1)
    print("recorded", [a["name"] for a in universe])


if __name__ == "__main__":
    main()
