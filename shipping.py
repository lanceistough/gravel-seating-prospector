"""
shipping.py — care packages: addresses creators send in DMs → Lance picks products → ship → check in.

Flow
  1. A creator replies with an address (picked up by the Beeper sync, or loaded from history).
     detect_and_record() spots it, parses it (Claude if available, else a simple pattern),
     and files a shipment.
       US address     → status 'needs products', a short thank-you DM is queued once.
       Non-US address → status 'on hold' (we only ship domestic for now). No DM is sent;
                        Lance decides what to say.
  2. Shipping tab: Lance ticks products per person → 'ready'.
  3. Packing list + Pirate Ship CSV for the ready ones; he buys labels and pastes tracking
     → 'shipped'.
  4. CHECKIN_DAYS after shipping, a check-in DM is queued (due_checkins(), run from the sync).
"""
import json
import os
import re
import threading

STATUSES = ["needs products", "ready", "awaiting address", "shipped", "delivered", "posted", "on hold", "done"]
SENT = ("shipped", "delivered", "posted", "done")
# (picker name, Shopify product title, variant). The picker groups by the part before " — ".
CATALOG = [
    ("Summit Plus Toiletry Bag — Black Ash", "Summit Plus Toiletry Bag Black Ash", "46469828182151"),
    ("Summit Plus Toiletry Bag — Lake", "Summit Plus Toiletry Bag Lake", "46469830443143"),
    ("Summit Plus Toiletry Bag — Fern", "Summit Plus Toiletry Bag Fern", "46469832638599"),
    ("UltraPak™ Daily Blanket — Lavender", "UltraPak™ Daily Blanket Lavender", "44579610296455"),
    ("UltraPak™ Daily Blanket — Cloudwash", "UltraPak™ Daily Blanket Cloudwash", "42941328916615"),
    ("UltraPak™ Daily Blanket — Spruce", "UltraPak™ Daily Blanket Spruce", "41758697848967"),
    ("UltraPak™ Daily Blanket — Black", "UltraPak™ Daily Blanket Black", "41758696865927"),
    ("Layover™ Blanket — Blue", "Layover™ Blanket Blue", "34738409832583"),
    ("Layover™ Blanket — Quartz", "Layover™ Blanket Quartz", "40463840870535"),
    ("Layover™ Blanket — Black", "Layover™ Blanket Black", "40838411321479"),
    ("Layover™ Blanket — Polar", "Layover™ Blanket Polar", "42941322166407"),
    ("Explorer PLUS™ Toiletry Bag — Black", "Explorer Plus™ Toiletry Bag", "39821854605447"),
    ("Explorer PLUS™ Toiletry Bag — Glacier", "Explorer PLUS™ Toiletry Bag Glacier", "42981665341575"),
    ("Beacon Carabiner (AirTag) — Black", "Beacon Carabiner Black", "43262277943431"),
    ("Beacon Carabiner (AirTag) — Orange", "Beacon Carabiner Orange", "43262278238343"),
    ("Beacon Carabiner (AirTag) — Blue", "Beacon Carabiner Blue", "43262278271111"),
    ("Beacon Carabiner (AirTag) — Weathered Aluminum", "Beacon Carabiner Weathered Aluminum", "43262278303879"),
    ("Beacon Carabiner (AirTag) — Brown", "Beacon Carabiner Brown", "43262278336647"),
    ("Laptop Case — Glacier", "Laptop Case Glacier", "42981662490759"),
    ("Laptop Case — Black", "Laptop Case Black", "40167572635783"),
    ("Cap — Trail", "Trail Cap", "43057506353287"),
    ("Cap — Mono", "Mono Cap", "43057504485511"),
    ("Cap — Stack", "Stack Cap", "43057497866375"),
    ("Cap — Stamp", "Stamp Cap", "43057501929607"),
    ("Cap — Globe (Red)", "Globe Cap", "44016672342151"),
    ("Cap — Lock Up (Amber)", "Lock Up Cap", "44024090099847"),
    ("Cap — Mark (Green)", "Mark Cap", "44066882420871"),
]
SHOPIFY_VARIANTS = {n: "gid://shopify/ProductVariant/" + v for n, _, v in CATALOG}
SHOPIFY_ALIASES = {t: n for n, t, _ in CATALOG}   # older picks used the plain Shopify title
DEFAULT_PRODUCTS = list(SHOPIFY_VARIANTS)
DEFAULT_THANKS = "amazing, thank you!! we'll get it out to you soon 🙌"
DEFAULT_TRACKING = "it's on the way!! 📦 here's your tracking: {tracking}"
DEFAULT_CHECKIN = "hey! did the package make it to you ok? hope you love it"
CHECKIN_DAYS = 10

US_STATES = set("""AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ
NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC PR""".split())
STATE_NAMES = {"alabama", "alaska", "arizona", "arkansas", "california", "colorado", "connecticut",
               "delaware", "florida", "georgia", "hawaii", "idaho", "illinois", "indiana", "iowa",
               "kansas", "kentucky", "louisiana", "maine", "maryland", "massachusetts", "michigan",
               "minnesota", "mississippi", "missouri", "montana", "nebraska", "nevada", "new hampshire",
               "new jersey", "new mexico", "new york", "north carolina", "north dakota", "ohio",
               "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina", "south dakota",
               "tennessee", "texas", "utah", "vermont", "virginia", "washington", "west virginia",
               "wisconsin", "wyoming"}
_US_ZIP = re.compile(r"\b([A-Z]{2})[ ,.]*(\d{5})(?:-\d{4})?\b")
_ANY_POSTCODE = re.compile(r"\b(\d{4,6}|[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2})\b")
_STREETISH = re.compile(r"\b\d{1,6}\s+\w+|p\.?\s?o\.?\s?box|\bstr(asse|aße|\.)|\bweg\b|\bgasse\b|\bvej\b|\bgata\b",
                        re.I)


def utcnow():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def init_tables(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS shipments (
            prospect_id   INTEGER PRIMARY KEY REFERENCES prospects(id),
            name          TEXT DEFAULT '',
            address1      TEXT DEFAULT '',
            address2      TEXT DEFAULT '',
            city          TEXT DEFAULT '',
            state         TEXT DEFAULT '',
            zip           TEXT DEFAULT '',
            country       TEXT DEFAULT 'US',
            raw_text      TEXT DEFAULT '',
            note          TEXT DEFAULT '',
            status        TEXT DEFAULT 'needs products',
            products      TEXT DEFAULT '[]',
            tracking      TEXT DEFAULT '',
            received_at   TEXT,
            picked_at     TEXT,
            shipped_at    TEXT,
            thanks_queued TEXT,
            checkin_queued TEXT,
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS shipment_history (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            prospect_id INTEGER REFERENCES prospects(id),
            products    TEXT DEFAULT '[]',
            tracking    TEXT DEFAULT '',
            status      TEXT DEFAULT '',
            shipped_at  TEXT,
            archived_at TEXT
        );
    """)
    cols = {r[1] for r in db.execute("PRAGMA table_info(shipments)")}
    if "trusted" not in cols:
        db.execute("ALTER TABLE shipments ADD COLUMN trusted INTEGER DEFAULT 0")
        db.execute("ALTER TABLE shipments ADD COLUMN trusted_at TEXT")
    if not db.execute("SELECT 1 FROM outreach_settings WHERE key='shipping_catalog_v3'").fetchone():
        # One-time: swap the old colorless list (and Slim, out of stock) for the Shopify-matched one,
        # and rename picks on boxes that haven't gone out to the new names.
        _set_setting(db, "shipping_products", DEFAULT_PRODUCTS)
        for r in db.execute("SELECT prospect_id, products FROM shipments WHERE status IN "
                            "('needs products','ready','awaiting address','on hold')").fetchall():
            old_p = json.loads(r[1] or "[]")
            new_p = [SHOPIFY_ALIASES.get(x, x) for x in old_p]
            if new_p != old_p:
                db.execute("UPDATE shipments SET products=? WHERE prospect_id=?", [json.dumps(new_p), r[0]])
        _set_setting(db, "shipping_catalog_v3", True)
    if not db.execute("SELECT 1 FROM outreach_settings WHERE key='shipping_catalog_v4'").fetchone():
        cur_list = _setting(db, "shipping_products", DEFAULT_PRODUCTS)
        if "Laptop Case — Black" not in cur_list:
            i = cur_list.index("Laptop Case — Glacier") + 1 if "Laptop Case — Glacier" in cur_list else len(cur_list)
            cur_list.insert(i, "Laptop Case — Black")
            _set_setting(db, "shipping_products", cur_list)
        _set_setting(db, "shipping_catalog_v4", True)
    for c in ("shopify_order_id", "shopify_order_name", "tracking_url", "carrier", "tracking_dm_queued"):
        if c not in cols:
            db.execute(f"ALTER TABLE shipments ADD COLUMN {c} TEXT DEFAULT ''")
    db.commit()


# ── Settings ──────────────────────────────────────────────────────────────────

def _setting(db, key, default):
    row = db.execute("SELECT value FROM outreach_settings WHERE key=?", [key]).fetchone()
    return json.loads(row[0]) if row else default


def _set_setting(db, key, value):
    db.execute("""INSERT INTO outreach_settings (key, value) VALUES (?, ?)
                  ON CONFLICT(key) DO UPDATE SET value=excluded.value""", [key, json.dumps(value)])


def get_config(db):
    return {"products": _setting(db, "shipping_products", DEFAULT_PRODUCTS),
            "thanks": _setting(db, "shipping_thanks", DEFAULT_THANKS),
            "checkin": _setting(db, "shipping_checkin", DEFAULT_CHECKIN),
            "tracking_msg": _setting(db, "shipping_tracking_msg", DEFAULT_TRACKING),
            "auto_thanks": _setting(db, "shipping_auto_thanks", True)}


def save_config(db, data):
    if isinstance(data.get("products"), list):
        prods = [str(p).strip()[:80] for p in data["products"] if str(p).strip()][:20]
        _set_setting(db, "shipping_products", prods)
    for k in ("thanks", "checkin", "tracking_msg"):
        if k in data and str(data[k]).strip():
            _set_setting(db, "shipping_" + k, str(data[k]).strip()[:1000])
    if "auto_thanks" in data:
        _set_setting(db, "shipping_auto_thanks", bool(data["auto_thanks"]))
    db.commit()
    return get_config(db)


# ── Address detection ────────────────────────────────────────────────────────

def looks_like_address(text):
    t = text or ""
    if len(t) < 12 or not re.search(r"\d", t):
        return False
    if _US_ZIP.search(t.upper()) or re.search(r"p\.?\s?o\.?\s?box", t, re.I):
        return True
    return bool(_STREETISH.search(t) and _ANY_POSTCODE.search(t.upper()))


def _pattern_parse(text):
    """Best-effort parse without Claude. Good enough to file it; Lance can edit on the tab."""
    flat = " ".join((text or "").split())
    m = None
    for m in _US_ZIP.finditer(flat.upper()):
        pass
    is_us = bool(m and m.group(1) in US_STATES) or any(s in flat.lower() for s in STATE_NAMES)
    out = {"is_address": True, "name": "", "address1": flat[:200], "address2": "", "city": "",
           "state": "", "zip": "", "country": "US" if is_us else "", "note": "Parsed without Claude: check it."}
    if m and m.group(1) in US_STATES:
        out.update(state=m.group(1), zip=m.group(2))
    return out


PARSE_SYSTEM = """You read Instagram DM replies to a small US brand that asked for a shipping address to send a free care package. Pull out the mailing address.
- is_address: true only if the message contains a mailing address.
- country: ISO 2-letter code (US, CA, GB, DE...). Infer it from the address itself.
- state: 2-letter code for US addresses.
- note: anything the shipper should know, in a few words (e.g. "PO Box for USPS; street address for UPS/FedEx", "mom's house, lives abroad", "away until January"). Empty if nothing.
- If several addresses are given, use the USPS one in address1/address2 and mention the other in note.
- Copy names and street lines as written; fix only spacing and obvious capitalization."""

_FIELDS = ("name", "address1", "address2", "city", "state", "zip", "country", "note")
ADDRESS_SCHEMA = {
    "type": "object",
    "properties": {"is_address": {"type": "boolean"}, **{k: {"type": "string"} for k in _FIELDS}},
    "required": ["is_address", *_FIELDS],
    "additionalProperties": False,
}


def parse_address(text):
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return _pattern_parse(text)
    import anthropic
    from outreach_agent import MODEL
    try:
        resp = anthropic.Anthropic().beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            output_config={"effort": "medium",
                           "format": {"type": "json_schema", "schema": ADDRESS_SCHEMA}},
            system=PARSE_SYSTEM,
            messages=[{"role": "user", "content": text[:3000]}],
        )
        if resp.stop_reason == "refusal":
            raise ValueError("Claude declined")
        data = json.loads(next(b.text for b in resp.content if b.type == "text"))
    except anthropic.APIStatusError as e:   # keep the API's own words so a failure is diagnosable
        out = _pattern_parse(text)
        out["note"] = f"Couldn't parse automatically (API {e.status_code}: {str(e.message)[:160]}). Check it."
        return out
    except Exception as e:  # never let parsing break the sync
        out = _pattern_parse(text)
        out["note"] = f"Couldn't parse automatically ({type(e).__name__}: {str(e)[:120]}). Check it."
        return out
    for k in _FIELDS:
        data[k] = str(data.get(k) or "").strip()
    data["country"] = data["country"].upper()[:2]
    data["state"] = data["state"].upper() if data["country"] == "US" else data["state"]
    return data


def _queue_dm(db, prospect_id, stage, text):
    """Queue a canned DM for the Mac helper to send through Beeper (source='auto': never a
    training example, and only ever queued once per shipment step)."""
    if not text or not os.environ.get("SYNC_SECRET"):
        return False
    db.execute("""INSERT INTO outreach_messages (prospect_id, stage, draft, final_text, status,
                  created_by, sent_by, source) VALUES (?, ?, ?, ?, 'queued', 1, 1, 'auto')""",
               [prospect_id, stage, text, text])
    return True


def _set_status(db, prospect_id, status):
    db.execute("""INSERT INTO prospect_meta (prospect_id, outreach_status, updated_at)
                  VALUES (?, ?, CURRENT_TIMESTAMP)
                  ON CONFLICT(prospect_id) DO UPDATE SET outreach_status=excluded.outreach_status,
                  updated_at=CURRENT_TIMESTAMP""", [prospect_id, status])


def record(db, prospect_id, text, received_at=None, thank=True, parsed=None):
    """File an address for a creator. Returns the shipment row as a dict, or None if the
    text doesn't hold an address. Re-sending an address updates it until products are picked."""
    p = parsed or parse_address(text)
    if not p.get("is_address"):
        return None
    cur = db.execute("SELECT * FROM shipments WHERE prospect_id=?", [prospect_id]).fetchone()
    if cur and cur["status"] not in ("needs products", "on hold", "awaiting address"):
        return dict(cur)   # already packed or shipped: leave it alone
    picked = json.loads(cur["products"] or "[]") if cur else []
    country = (p.get("country") or "").upper()
    us = country == "US"
    status = ("ready" if picked else "needs products") if us else "on hold"
    note = p.get("note") or ""
    if cur and cur["note"] and cur["status"] == "awaiting address":
        note = (cur["note"] + " " + note).strip()
    if not country:
        note = ("Couldn't tell which country this is, so nothing was sent. Edit the address and "
                "click 'Ship it anyway' if it's in the US. " + note).strip()
    elif not us:
        note = ("Outside the US (" + country + "). We only ship domestic for now. " + note).strip()
    vals = [p.get("name", ""), p.get("address1", ""), p.get("address2", ""), p.get("city", ""),
            p.get("state", ""), p.get("zip", ""), country, text[:2000], note, status,
            received_at or utcnow()]
    if cur:
        db.execute("""UPDATE shipments SET name=?, address1=?, address2=?, city=?, state=?, zip=?,
                      country=?, raw_text=?, note=?, status=?, received_at=?, updated_at=CURRENT_TIMESTAMP
                      WHERE prospect_id=?""", vals + [prospect_id])
    else:
        db.execute("""INSERT INTO shipments (name, address1, address2, city, state, zip, country,
                      raw_text, note, status, received_at, prospect_id)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", vals + [prospect_id])
    addr = ", ".join(x for x in (p.get("name"), p.get("address1"), p.get("address2"), p.get("city"),
                                 " ".join(x for x in (p.get("state"), p.get("zip")) if x),
                                 p.get("country")) if x)
    db.execute("""INSERT INTO prospect_meta (prospect_id, address_collected, updated_at)
                  VALUES (?, ?, CURRENT_TIMESTAMP)
                  ON CONFLICT(prospect_id) DO UPDATE SET address_collected=excluded.address_collected,
                  updated_at=CURRENT_TIMESTAMP""", [prospect_id, addr[:500]])
    _set_status(db, prospect_id, "address received")
    row = db.execute("SELECT * FROM shipments WHERE prospect_id=?", [prospect_id]).fetchone()
    cfg = get_config(db)
    if us and thank and cfg["auto_thanks"] and not row["thanks_queued"]:
        if _queue_dm(db, prospect_id, "conversation", cfg["thanks"]):
            db.execute("UPDATE shipments SET thanks_queued=? WHERE prospect_id=?", [utcnow(), prospect_id])
    return dict(db.execute("SELECT * FROM shipments WHERE prospect_id=?", [prospect_id]).fetchone())


def scan_inbound(db_path, prospect_id, texts):
    """Called after the sync imports new inbound messages: check them for an address in the
    background (a Claude call takes a few seconds and the sync shouldn't wait on it)."""
    texts = [t for t in texts if looks_like_address(t)]
    if not texts:
        return

    def run():
        import sqlite3
        db = sqlite3.connect(db_path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            record(db, prospect_id, "\n".join(texts))
            db.commit()
        finally:
            db.close()
    threading.Thread(target=run, daemon=True).start()


def plan(db, prospect_id, products, note=""):
    """Pick products before the address arrives. The creator waits as 'awaiting address' and
    moves straight to 'ready' when a US address comes in."""
    prods = [str(x).strip()[:80] for x in products if str(x).strip()][:20]
    cfg = get_config(db)
    missing = [x for x in prods if x not in cfg["products"]]
    if missing:
        _set_setting(db, "shipping_products", cfg["products"] + missing)
    cur = db.execute("SELECT * FROM shipments WHERE prospect_id=?", [prospect_id]).fetchone()
    if not cur:
        db.execute("""INSERT INTO shipments (prospect_id, status, products, country, note, picked_at)
                      VALUES (?, 'awaiting address', ?, '', ?, ?)""",
                   [prospect_id, json.dumps(prods), note[:500], utcnow()])
    elif cur["status"] in ("awaiting address", "needs products", "ready"):
        status = cur["status"] if cur["status"] == "awaiting address" else ("ready" if prods else "needs products")
        db.execute("""UPDATE shipments SET products=?, status=?, picked_at=?, note=CASE WHEN ?='' THEN note ELSE ? END,
                      updated_at=CURRENT_TIMESTAMP WHERE prospect_id=?""",
                   [json.dumps(prods), status, utcnow(), note, note[:500], prospect_id])
    else:
        return {"status": cur["status"], "skipped": "already shipped or on hold"}
    return dict(db.execute("SELECT * FROM shipments WHERE prospect_id=?", [prospect_id]).fetchone())


# ── Check-ins ────────────────────────────────────────────────────────────────

def due_checkins(db):
    """Queue the check-in DM for packages shipped CHECKIN_DAYS ago. Safe to call often."""
    rows = db.execute(f"""SELECT prospect_id FROM shipments WHERE status='shipped'
                          AND checkin_queued IS NULL AND country='US'
                          AND shipped_at <= datetime('now', '-{CHECKIN_DAYS} days')""").fetchall()
    text = get_config(db)["checkin"]
    n = 0
    for r in rows:
        if _queue_dm(db, r["prospect_id"], "shipped", text):
            db.execute("UPDATE shipments SET checkin_queued=? WHERE prospect_id=?", [utcnow(), r["prospect_id"]])
            n += 1
    return n


# ── Tab data and updates ─────────────────────────────────────────────────────

def listing(db):
    rows = db.execute("""
        SELECT s.*, p.username, p.full_name, p.followers, p.bio, p.recent_images,
               (SELECT ROUND(AVG(rating), 1) FROM ratings r WHERE r.prospect_id=p.id AND r.rating>0) AS avg_rating,
               (SELECT GROUP_CONCAT(COALESCE(NULLIF(u.name, ''), u.email) || ' ' || r.rating, ', ')
                  FROM ratings r JOIN users u ON u.id = r.user_id
                  WHERE r.prospect_id=p.id AND r.rating>0) AS rated_by
        FROM shipments s JOIN prospects p ON p.id = s.prospect_id
        ORDER BY s.received_at DESC, p.username
    """).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["products"] = json.loads(d["products"] or "[]")
        imgs = json.loads(d.pop("recent_images") or "[]")
        d["image"] = imgs[0] if imgs else ""
        d["bio"] = (d["bio"] or "")[:160]
        d["history"] = [dict(h, products=json.loads(h["products"] or "[]")) for h in db.execute(
            "SELECT products, tracking, shipped_at FROM shipment_history WHERE prospect_id=? ORDER BY id DESC",
            [d["prospect_id"]])]
        out.append(d)
    return {"shipments": out, "config": get_config(db), "checkin_days": CHECKIN_DAYS,
            "statuses": STATUSES}


EDITABLE = ("name", "address1", "address2", "city", "state", "zip", "country", "note", "tracking")


def update(db, prospect_id, data):
    cur = db.execute("SELECT * FROM shipments WHERE prospect_id=?", [prospect_id]).fetchone()
    if not cur:
        raise ValueError("No shipment for this creator.")
    sets, args = [], []
    for k in EDITABLE:
        if k in data:
            v = str(data[k] or "").strip()[:500]
            if k == "country":
                v = v.upper()[:2] or "US"
            sets.append(f"{k}=?")
            args.append(v)
    if isinstance(data.get("products"), list):
        prods = [str(x)[:80] for x in data["products"]][:20]
        sets.append("products=?")
        args.append(json.dumps(prods))
        # While picking (keep_status), ticking boxes only saves; "Done picking" moves them to ready.
        if cur["status"] in ("needs products", "ready") and cur["address1"] and not data.get("keep_status") \
                and not (prods and cur["status"] == "ready"):
            sets += ["status=?", "picked_at=?"]
            args += ["ready" if prods else "needs products", utcnow() if prods else None]
    if "trusted" in data:
        t = 1 if data["trusted"] else 0
        sets += ["trusted=?", "trusted_at=?"]
        args += [t, utcnow() if t else None]
    status = data.get("status")
    if status in STATUSES:
        sets.append("status=?")
        args.append(status)
        if status in SENT and status != "done" and not cur["shipped_at"]:
            sets.append("shipped_at=?")
            args.append(utcnow())
            _set_status(db, prospect_id, "shipped")
            db.execute("""UPDATE prospect_meta SET product_sent=? WHERE prospect_id=?""",
                       [", ".join(json.loads(cur["products"] or "[]"))[:300], prospect_id])
    if sets:
        db.execute(f"UPDATE shipments SET {', '.join(sets)}, updated_at=CURRENT_TIMESTAMP WHERE prospect_id=?",
                   args + [prospect_id])
        db.commit()
    return dict(db.execute("SELECT * FROM shipments WHERE prospect_id=?", [prospect_id]).fetchone())


def send_drop(db, prospect_ids, products):
    """Send new products to trusted partners. Their last package moves to history and the
    creator goes back to 'Ready to pack' with the new products, same address."""
    prods = [str(x).strip()[:80] for x in products if str(x).strip()][:20]
    if not prods:
        raise ValueError("Pick at least one product.")
    done, skipped = [], []
    for pid in prospect_ids:
        cur = db.execute("SELECT s.*, p.username FROM shipments s JOIN prospects p ON p.id=s.prospect_id "
                         "WHERE s.prospect_id=?", [pid]).fetchone()
        if not cur or not cur["address1"]:
            skipped.append({"prospect_id": pid, "why": "no address on file"}); continue
        if cur["status"] == "on hold":
            skipped.append({"username": cur["username"], "why": "outside the US"}); continue
        if cur["status"] in SENT:
            db.execute("""INSERT INTO shipment_history (prospect_id, products, tracking, status, shipped_at, archived_at)
                          VALUES (?,?,?,?,?,?)""", [pid, cur["products"], cur["tracking"], cur["status"],
                                                     cur["shipped_at"], utcnow()])
            new = prods
            db.execute("""UPDATE shipments SET products=?, status='ready', tracking='', shipped_at=NULL,
                          checkin_queued=NULL, picked_at=?, updated_at=CURRENT_TIMESTAMP WHERE prospect_id=?""",
                       [json.dumps(new), utcnow(), pid])
        else:   # hasn't shipped yet: add to the box that's going out
            new = json.loads(cur["products"] or "[]")
            new += [x for x in prods if x not in new]
            db.execute("""UPDATE shipments SET products=?, status='ready', picked_at=?, updated_at=CURRENT_TIMESTAMP
                          WHERE prospect_id=?""", [json.dumps(new), utcnow(), pid])
        done.append(cur["username"])
    db.commit()
    return {"added": done, "skipped": skipped}


def _rows_for(db, ids):
    if not ids:
        return []
    q = ",".join("?" * len(ids))
    return db.execute(f"""SELECT s.*, p.username FROM shipments s JOIN prospects p ON p.id=s.prospect_id
                          WHERE s.prospect_id IN ({q}) ORDER BY p.username""", ids).fetchall()


def pirateship_csv(db, ids):
    """Spreadsheet for Pirate Ship's 'Import spreadsheet' (it lets you match columns on upload)."""
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Name", "Address Line 1", "Address Line 2", "City", "State", "Zipcode", "Country",
                "Order ID", "Products"])
    for r in _rows_for(db, ids):
        w.writerow([r["name"] or r["username"], r["address1"], r["address2"], r["city"], r["state"],
                    r["zip"], r["country"], "@" + r["username"],
                    "; ".join(json.loads(r["products"] or "[]"))])
    return buf.getvalue()


def packing_rows(db, ids):
    out = []
    for r in _rows_for(db, ids):
        d = dict(r)
        d["products"] = json.loads(d["products"] or "[]")
        out.append(d)
    return out


# ── Shopify ──────────────────────────────────────────────────────────────────
# Each ready box becomes a $0 Shopify order (tagged "seeding"). Lance buys the label in
# Shopify; Shopify's fulfillment webhook posts the tracking number back here.

def ready_for_shopify(db):
    rows = db.execute("""SELECT s.*, p.username FROM shipments s JOIN prospects p ON p.id=s.prospect_id
                         WHERE s.status='ready' ORDER BY p.username""").fetchall()
    out = []
    for r in rows:
        d = dict(r, products=json.loads(r["products"] or "[]"))
        d["lines"] = [{"product": p, "variant_id": SHOPIFY_VARIANTS.get(p)} for p in d["products"]]
        d["unmatched"] = [p for p in d["products"] if p not in SHOPIFY_VARIANTS]
        out.append(d)
    return out


def set_shopify_order(db, prospect_id, order_id, order_name):
    cur = db.execute("SELECT shopify_order_id FROM shipments WHERE prospect_id=?", [prospect_id]).fetchone()
    if not cur:
        raise ValueError("No shipment for this creator.")
    if cur["shopify_order_id"] and cur["shopify_order_id"] != order_id:
        raise ValueError("This box already has a Shopify order: " + cur["shopify_order_id"])
    db.execute("UPDATE shipments SET shopify_order_id=?, shopify_order_name=?, updated_at=CURRENT_TIMESTAMP "
               "WHERE prospect_id=?", [str(order_id), str(order_name)[:40], prospect_id])
    db.commit()


def _order_key(order_id):
    s = str(order_id or "")
    return s.rsplit("/", 1)[-1]


def apply_fulfillment(db, order_id, tracking, tracking_url="", carrier="", shipment_status=""):
    """Shopify fulfillment created/updated → tracking on the card, status shipped (or delivered)."""
    key = _order_key(order_id)
    if not key:
        return None
    row = None
    for r in db.execute("SELECT prospect_id, shopify_order_id, status FROM shipments WHERE shopify_order_id != ''"):
        if _order_key(r["shopify_order_id"]) == key:
            row = r
            break
    if not row:
        return None
    pid = row["prospect_id"]
    db.execute("UPDATE shipments SET tracking_url=?, carrier=? WHERE prospect_id=?",
               [str(tracking_url or "")[:500], str(carrier or "")[:60], pid])
    data = {}
    if tracking:
        data["tracking"] = tracking
    if (shipment_status or "").lower() == "delivered" and row["status"] in ("ready", "shipped"):
        data["status"] = "delivered"
    elif row["status"] in ("ready", "needs products"):
        data["status"] = "shipped"
    update(db, pid, data)
    # Send the creator their tracking once, the first time Shopify gives us a number.
    cur = db.execute("SELECT tracking, tracking_url, tracking_dm_queued, country FROM shipments WHERE prospect_id=?",
                     [pid]).fetchone()
    if tracking and not cur["tracking_dm_queued"] and (cur["country"] or "US") == "US":
        link = cur["tracking_url"] or cur["tracking"]
        text = get_config(db)["tracking_msg"].replace("{tracking}", link)
        if _queue_dm(db, pid, "shipped", text):
            db.execute("UPDATE shipments SET tracking_dm_queued=? WHERE prospect_id=?", [utcnow(), pid])
    db.commit()
    return pid


def digest(db, since=None):
    """For the morning note: what's waiting on Lance."""
    counts = {s: 0 for s in STATUSES}
    for r in db.execute("SELECT status, COUNT(*) n FROM shipments GROUP BY status"):
        counts[r["status"]] = r["n"]
    new = []
    if since:
        new = [dict(r) for r in db.execute("""
            SELECT p.username, s.city, s.state, s.country, s.status, s.received_at
            FROM shipments s JOIN prospects p ON p.id=s.prospect_id
            WHERE s.created_at > ? ORDER BY s.received_at""", [since])]
    return {"counts": counts, "new": new}
