#!/usr/bin/env python3
"""Morning note for care packages: prints what's waiting on Lance in the Shipping tab.
Read-only. Uses the same config as beeper_sync.py (~/.config/productseeding/beeper.env)."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import beeper_sync as bs  # noqa: E402


def main():
    env = bs.load_env()
    since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d %H:%M:%S")
    d = bs.app_call(env, f"/api/sync/shipping-digest?since={since.replace(' ', '%20')}")
    c = d["counts"]
    print(f"Needs products: {c.get('needs products', 0)} · Ready to pack: {c.get('ready', 0)} · "
          f"On hold (outside US): {c.get('on hold', 0)} · Shipped: {c.get('shipped', 0)}")
    new = d.get("new") or []
    if new:
        print(f"\nNew addresses in the last 24 hours ({len(new)}):")
        for n in new:
            where = ", ".join(x for x in (n.get("city"), n.get("state")) if x) or n.get("country") or "?"
            print(f"  @{n['username']} ({where}) → {n['status']}")
    else:
        print("\nNo new addresses in the last 24 hours.")
    print("\nPick products: https://www.productseeding.app/?tab=shipping")


if __name__ == "__main__":
    main()
