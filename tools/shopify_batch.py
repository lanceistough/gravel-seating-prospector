#!/usr/bin/env python3
"""Daily seeding orders: turn ready boxes into $0 Shopify orders (the 3PL ships them).

  shopify_batch.py pending [N]                  → JSON list of up to N boxes that need an order
                                                  (oldest picked first), with the draftOrderCreate input
  shopify_batch.py record PID ORDER_GID NAME    → save the Shopify order on the creator's card

Uses the same config as beeper_sync.py (~/.config/productseeding/beeper.env).
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import beeper_sync as bs  # noqa: E402


def pending(n):
    env = bs.load_env()
    d = bs.app_call(env, "/api/sync/shopify/ready")
    boxes = [s for s in d["shipments"] if not s.get("shopify_order_id")]
    boxes.sort(key=lambda s: s.get("picked_at") or s.get("updated_at") or "")
    out, skipped = [], []
    for s in boxes:
        if s.get("unmatched") or not s.get("products"):
            skipped.append({"username": s["username"], "why": "products not in the Shopify list: "
                            + ", ".join(s.get("unmatched") or ["none picked"])})
            continue
        if (s.get("country") or "US").upper() != "US" or not s.get("address1"):
            skipped.append({"username": s["username"], "why": "not a complete US address"})
            continue
        if len(out) >= n:
            continue
        nm = (s.get("name") or "").strip()
        first, last = (nm.split(" ", 1) + [""])[:2] if nm else ("", "@" + s["username"])
        out.append({
            "prospect_id": s["prospect_id"], "username": s["username"], "products": s["products"],
            "input": {
                "lineItems": [{"variantId": l["variant_id"], "quantity": 1} for l in s["lines"]],
                "appliedDiscount": {"valueType": "PERCENTAGE", "value": 100, "title": "Creator seeding"},
                "shippingAddress": {"firstName": first, "lastName": last or "@" + s["username"],
                                    "address1": s["address1"], "address2": s.get("address2") or None,
                                    "city": s["city"], "provinceCode": s["state"], "zip": s["zip"],
                                    "countryCode": "US"},
                "tags": ["seeding", "productseeding.app"],
                "note": f"Creator seeding: @{s['username']} (productseeding.app)",
                "taxExempt": True,
                "shippingLine": {"title": "Seeding (free)",
                                 "priceWithCurrency": {"amount": "0", "currencyCode": "USD"}},
            }})
    print(json.dumps({"orders": out, "skipped": skipped,
                      "still_waiting": max(0, len(boxes) - len(skipped) - len(out))}, indent=1))


def record(pid, order_id, name):
    env = bs.load_env()
    print(bs.app_call(env, "/api/sync/shopify/order",
                      {"prospect_id": int(pid), "order_id": order_id, "order_name": name}))


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "pending":
        pending(int(sys.argv[2]) if len(sys.argv) > 2 else 5)
    elif len(sys.argv) == 5 and sys.argv[1] == "record":
        record(*sys.argv[2:])
    else:
        sys.exit(__doc__)
