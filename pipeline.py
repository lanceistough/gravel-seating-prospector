"""One place that says where every rated creator stands.

The stage is worked out from what actually happened (DMs sent, replies seen in
Beeper, the shipment record), so nobody has to set it by hand. The old manual
`outreach_status` field is only used for "not interested".
"""

STAGES = [
    # key, label, short help
    ("not_contacted", "Not contacted", "Rated, never DM'd."),
    ("dmd", "DM'd, no reply", "We messaged them. Waiting for them to answer."),
    ("talking", "Talking", "They replied, but no address yet."),
    ("needs_picks", "Address in: pick products", "They sent a US address. Pick what goes in the box."),
    ("ready", "Ready to pack", "Products picked. Pack it, buy the label, add tracking."),
    ("shipped", "Shipped", "On the way."),
    ("delivered", "Delivered", "They have it. Waiting to see if they post."),
    ("posted", "Posted", "They posted about it."),
    ("partner", "Trusted partner", "Homies. They get new product drops."),
    ("done", "Done", "Nothing more to do."),
    ("on_hold", "On hold (outside US)", "International. We only ship domestic for now."),
    ("not_interested", "Not interested", "Said no, or marked not interested."),
]
LABELS = {k: l for k, l, _ in STAGES}

SYSTEM_NOTICES = ("You can't message this account", "You can\u2019t message this account")

SHIP_TO_STAGE = {
    "needs products": "needs_picks", "ready": "ready", "shipped": "shipped",
    "delivered": "delivered", "posted": "posted", "done": "done", "on hold": "on_hold",
}


def _ts(v):
    """Beeper gives 2026-12-16T18:00:00.000Z, SQLite gives 2026-12-16 18:00:00 (both UTC); make them comparable."""
    return (v or "").replace("T", " ").replace("Z", "")[:19]


def _rows(db, sql, args=()):
    return db.execute(sql, args).fetchall()


def compute(db):
    """Returns {"stages": [...], "creators": [...], "needs_you": {...}}."""
    creators = _rows(db, """
        SELECT p.id, p.username, p.full_name, p.followers, p.profile_url,
               ROUND(AVG(r.rating), 1) AS avg_rating,
               COALESCE(m.outreach_status, '') AS outreach_status
        FROM prospects p
        JOIN ratings r ON r.prospect_id = p.id AND r.rating > 0
        LEFT JOIN prospect_meta m ON m.prospect_id = p.id
        WHERE (p.excluded IS NULL OR p.excluded = '')
        GROUP BY p.id""")

    sent = {r[0]: {"first": r[1], "last": r[2], "n": r[3]} for r in _rows(db, """
        SELECT prospect_id, MIN(sent_at), MAX(sent_at), COUNT(*) FROM outreach_messages
        WHERE status='sent' GROUP BY prospect_id""")}
    queued = {r[0] for r in _rows(db, "SELECT DISTINCT prospect_id FROM outreach_messages WHERE status='queued'")}
    chats = {r["prospect_id"]: dict(r) for r in _rows(db, """
        SELECT prospect_id, last_inbound_at, last_inbound_text, last_outbound_at FROM beeper_chats""")}
    past = {r[0] for r in _rows(db, "SELECT prospect_id FROM history_checks WHERE found=1")}
    ships = {r["prospect_id"]: dict(r) for r in _rows(db, """
        SELECT prospect_id, status, products, trusted, received_at, shipped_at, updated_at FROM shipments""")}

    out = []
    for c in creators:
        pid = c["id"]
        s, ch, sm = ships.get(pid), chats.get(pid) or {}, sent.get(pid)
        last_in = _ts(ch.get("last_inbound_at"))
        if (ch.get("last_inbound_text") or "").startswith(SYSTEM_NOTICES):
            last_in = ""  # Instagram's own notice, not something they wrote
        last_out = max(_ts(ch.get("last_outbound_at")), _ts((sm or {}).get("last")))
        replied = bool(last_in)
        unanswered = bool(last_in) and (not last_out or last_in > last_out)
        contacted = bool(sm) or bool(ch.get("last_outbound_at")) or pid in past or pid in queued
        picks = bool(s and s["status"] == "awaiting address")

        if s and s.get("trusted"):
            stage = "partner"
        elif s and s["status"] in SHIP_TO_STAGE:
            stage = SHIP_TO_STAGE[s["status"]]
        elif "not interested" in c["outreach_status"].lower():
            stage = "not_interested"
        elif replied:
            stage = "talking"
        elif contacted:
            stage = "dmd"
        else:
            stage = "not_contacted"

        since = {
            "dmd": (sm or {}).get("last") or ch.get("last_outbound_at"),
            "talking": last_in,
            "needs_picks": s and s["received_at"], "ready": s and s["received_at"],
            "shipped": s and s["shipped_at"],
        }.get(stage) or (s and s["updated_at"]) or ""
        detail = []
        if stage == "dmd" and pid in queued and not sm:
            detail.append("first DM queued")
        elif stage == "dmd" and pid in past and not sm:
            detail.append("DM'd before the app")
        if picks:
            detail.append("products already picked")
        if sm and stage in ("dmd", "talking"):
            detail.append(f"{sm['n']} DM{'s' if sm['n'] != 1 else ''} sent")

        out.append({
            "id": pid, "username": c["username"], "full_name": c["full_name"] or "",
            "followers": c["followers"] or 0, "avg_rating": c["avg_rating"] or 0,
            "profile_url": c["profile_url"] or f"https://instagram.com/{c['username']}",
            "stage": stage, "stage_label": LABELS[stage], "since": since or "",
            "detail": ", ".join(detail),
            # Only flag where a reply is the next step; once the address is in, the next step is shipping.
            "unanswered": unanswered and stage in ("dmd", "talking"),
            "last_reply": (ch.get("last_inbound_text") or "")[:200] if unanswered else "",
        })

    out.sort(key=lambda x: (-(x["avg_rating"] or 0), -(x["followers"] or 0)))
    counts = {}
    for x in out:
        counts[x["stage"]] = counts.get(x["stage"], 0) + 1
    needs_you = {
        "pick": [x["username"] for x in out if x["stage"] == "needs_picks"],
        "pack": [x["username"] for x in out if x["stage"] == "ready"],
        "reply": [x["username"] for x in out if x["unanswered"]],
    }
    return {
        "stages": [{"key": k, "label": l, "help": h, "count": counts.get(k, 0)} for k, l, h in STAGES],
        "creators": out, "needs_you": needs_you,
    }
