#!/usr/bin/env python3
"""
beeper_sync.py — connects productseeding.app to Instagram DMs through Beeper Desktop.

Runs on Lance's Mac (Beeper's API only listens on this machine), every ~2 minutes via launchd.
Each run:
  1. LEARN    — finds the Instagram chat for each creator in Outreach and uploads the messages
                in it, so DMs you send anywhere (Instagram, Beeper, the app) train the agent,
                and the app sees when a creator replies.
  2. SEND     — sends messages you queued with "Send via Beeper" in the app, as you, from your
                own Instagram account. Paced and capped to stay at human volume.
  3. REPORT   — tells the app what was sent / failed / seen.

Config: ~/.config/productseeding/beeper.env (chmod 600), created by install_beeper_sync.sh:
  BEEPER_ACCESS_TOKEN=...   (Beeper Desktop → Settings → Integrations → Approved connections)
  SYNC_SECRET=...           (same value as the SYNC_SECRET variable in Railway)
  APP_URL=https://www.productseeding.app

Usage:
  beeper_sync.py            one sync run (what launchd calls)
  beeper_sync.py --check    test the Beeper + app connection, change nothing
  beeper_sync.py --dry-run  do everything except send messages and report to the app
"""

import argparse, json, os, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone, timedelta
from pathlib import Path

CONF_DIR = Path.home() / ".config" / "productseeding"
ENV_FILE = CONF_DIR / "beeper.env"
CACHE_FILE = CONF_DIR / "beeper_cache.json"

MAX_SENDS_PER_RUN = 5          # never more than this per run (~2 min)
MAX_SENDS_PER_DAY = 40         # hard daily ceiling, well under anything bot-like
SECONDS_BETWEEN_SENDS = 25     # human pacing between consecutive sends
CHAT_RESCAN_MINUTES = 30       # how often to rescan the full Instagram inbox for new chats
HISTORY_PAGES_FIRST_TIME = 5   # when a creator's chat is first found, read this many pages back


def log(*a):
    print(datetime.now().strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def load_env():
    if not ENV_FILE.exists():
        sys.exit(f"Missing {ENV_FILE}. Run tools/install_beeper_sync.sh first.")
    env = {}
    for line in ENV_FILE.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    for k in ("BEEPER_ACCESS_TOKEN", "SYNC_SECRET"):
        if not env.get(k):
            sys.exit(f"{k} is empty in {ENV_FILE}.")
    env.setdefault("APP_URL", "https://www.productseeding.app")
    return env


def load_cache():
    try:
        return json.loads(CACHE_FILE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


def save_cache(c):
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    CACHE_FILE.write_text(json.dumps(c, indent=1))
    os.chmod(CACHE_FILE, 0o600)


# ── App API ──────────────────────────────────────────────────────────────────

def app_call(env, path, body=None):
    req = urllib.request.Request(
        env["APP_URL"].rstrip("/") + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": "Bearer " + env["SYNC_SECRET"], "Content-Type": "application/json",
                 "User-Agent": "productseeding-beeper-sync/1"},
        method="GET" if body is None else "POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            sys.exit("The app rejected the sync key (or the app isn't updated yet). "
                     "Check SYNC_SECRET matches the Railway variable exactly.")
        raise


# ── Beeper ───────────────────────────────────────────────────────────────────

def norm(u):
    return (u or "").strip().lstrip("@").lower()


def instagram_accounts(bp):
    accts = []
    for a in bp.accounts.list():
        tag = " ".join(str(x) for x in (a.network, a.account_id, getattr(a.bridge, "type", ""),
                                        getattr(a.bridge, "id", ""))).lower()
        if "instagram" in tag:
            accts.append(a)
    return accts


def other_participant(chat):
    for p in chat.participants.items:
        if not getattr(p, "is_self", False):
            return p
    return None


def scan_chats(bp, ig_ids, wanted):
    """Map creator username -> chat_id by walking the Instagram inbox (newest first)."""
    found = {}
    for chat in bp.chats.list(account_ids=ig_ids):
        if chat.type != "single":
            continue
        p = other_participant(chat)
        u = norm(getattr(p, "username", "")) if p else ""
        if u in wanted and u not in found:
            found[u] = chat.id
        if len(found) == len(wanted):
            break
    return found


def start_chat(bp, account_id, username):
    """Instagram chats can't be started from a bare handle: look the person up first and
    start the chat with their Instagram user ID. Refuses unless exactly one exact match."""
    hits = [c for c in bp.accounts.contacts.search(account_id, query=username).items
            if norm(c.username or "") == norm(username)]
    if len(hits) != 1:
        raise RuntimeError(f"couldn't find exactly one Instagram account @{username} ({len(hits)} matches)")
    started = bp.chats.start(account_id=account_id, user={"id": hits[0].id, "username": username})
    return started.chat_id or started.id


def read_messages(bp, chat_id, pages):
    msgs, n = [], 0
    for m in bp.messages.list(chat_id):
        msgs.append({"id": m.id, "text": m.text or "", "is_sender": bool(m.is_sender),
                     "timestamp": m.timestamp.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")})
        n += 1
        if n >= pages * 25:
            break
    return msgs


# ── Run ──────────────────────────────────────────────────────────────────────

def run(args):
    env = load_env()
    from beeper_desktop_api import BeeperDesktop
    bp = BeeperDesktop(access_token=env["BEEPER_ACCESS_TOKEN"])
    cache = load_cache()
    report = {"sent": [], "failed": [], "chats": [], "error": ""}

    try:
        ig = instagram_accounts(bp)
    except Exception as e:
        msg = f"Can't reach Beeper Desktop ({type(e).__name__}). Is Beeper open and the API enabled?"
        log(msg)
        if not args.dry_run and not args.check:
            app_call(env, "/api/sync/report", {"error": msg})
        return 1
    if not ig:
        msg = "No Instagram account connected in Beeper."
        log(msg)
        if not args.dry_run and not args.check:
            app_call(env, "/api/sync/report", {"error": msg})
        return 1
    ig_ids = [a.account_id for a in ig]

    state = app_call(env, "/api/sync/state")
    creators = {norm(c["username"]): c for c in state["creators"]}
    log(f"Instagram accounts in Beeper: {len(ig)} · creators to watch: {len(creators)} · "
        f"queued to send: {len(state['queued'])}")

    # 1) Find chats (cached; full inbox rescan every CHAT_RESCAN_MINUTES)
    chat_map = cache.get("chat_map", {})
    for u, c in creators.items():
        if c.get("chat_id"):
            chat_map[u] = c["chat_id"]
    last_scan = cache.get("last_scan", "")
    due = not last_scan or datetime.fromisoformat(last_scan) < datetime.now() - timedelta(minutes=CHAT_RESCAN_MINUTES)
    if due or args.check:
        missing = {u for u in creators if u not in chat_map}
        if missing:
            chat_map.update(scan_chats(bp, ig_ids, missing))
        cache["last_scan"] = datetime.now().isoformat()
    log(f"Creators with an Instagram chat: {sum(1 for u in creators if u in chat_map)}")
    if args.check:
        log("Check OK: Beeper and the app are both reachable. Nothing was changed.")
        return 0

    # 2) Read chats that changed since last time
    seen = cache.get("chat_activity", {})
    for u, chat_id in chat_map.items():
        if u not in creators:
            continue
        try:
            chat = bp.chats.retrieve(chat_id, max_participant_count=2)
        except Exception as e:
            log(f"skip @{u}: {type(e).__name__}")
            continue
        act = chat.last_activity.isoformat() if chat.last_activity else ""
        first_time = chat_id not in seen
        if not first_time and act and seen.get(chat_id) == act:
            continue
        msgs = read_messages(bp, chat_id, HISTORY_PAGES_FIRST_TIME if first_time else 1)
        report["chats"].append({"prospect_id": creators[u]["id"], "chat_id": chat_id, "messages": msgs})
        seen[chat_id] = act
    cache["chat_activity"] = seen

    # 3) Send queued messages (paced + capped)
    today = datetime.now().strftime("%Y-%m-%d")
    sent_today = cache.get("sent_today", {}).get(today, 0)
    for i, q in enumerate(state["queued"][:MAX_SENDS_PER_RUN]):
        if sent_today >= MAX_SENDS_PER_DAY:
            log("Daily send cap reached; the rest wait until tomorrow.")
            break
        u = norm(q["username"])
        if args.dry_run:
            log(f"[dry-run] would send to @{u}: {q['text'][:60]!r}")
            continue
        try:
            chat_id = q.get("chat_id") or chat_map.get(u)
            if not chat_id:
                chat_id = start_chat(bp, ig_ids[0], u)
                chat_map[u] = chat_id
            if i:
                time.sleep(SECONDS_BETWEEN_SENDS)
            r = bp.messages.send(chat_id, text=q["text"])
            report["sent"].append({"id": q["id"], "chat_id": chat_id, "external_id": r.pending_message_id})
            sent_today += 1
            log(f"sent to @{u}")
        except Exception as e:
            err = getattr(e, "message", "") or str(e) or type(e).__name__
            report["failed"].append({"id": q["id"], "error": f"{type(e).__name__}: {err}"[:300]})
            log(f"FAILED @{u}: {type(e).__name__}: {err}")
    cache["sent_today"] = {today: sent_today}
    cache["chat_map"] = chat_map

    if args.dry_run:
        log(f"[dry-run] would report {len(report['chats'])} chats; nothing sent or uploaded.")
        return 0
    res = app_call(env, "/api/sync/report", report)
    save_cache(cache)
    log(f"Reported: {res}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    sys.exit(run(ap.parse_args()))
