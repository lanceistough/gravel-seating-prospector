#!/usr/bin/env python3
"""Nightly: check @gravel's Instagram DMs on the USB Android phone for creators the app hasn't
checked yet, so nobody gets a first DM twice. Read-only on Instagram: it types only into the DM
search bar, opens threads and scrolls; it never types into a chat.

Beeper already records every NEW DM live. This covers OLD history Beeper never loaded.

  phone_history.py            check up to MAX_PER_RUN unchecked creators and report to the app
  phone_history.py --dry-run  same, but print instead of reporting
  phone_history.py handle ... check specific handles (prints only)

Safety: skips the run if the phone isn't connected, is locked, or another tool (the Reels Lab)
is driving it. Switches Instagram to @gravel if needed and switches back afterwards.
"""
import hashlib, json, os, re, subprocess, sys, time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import beeper_sync as bs  # noqa: E402  (load_env, app_call)

ADB = next((p for p in ("/opt/homebrew/bin/adb", "/usr/local/bin/adb") if os.path.exists(p)), "adb")
ACCOUNT = "gravel"
MAX_PER_RUN = 40
BUSY_PATTERNS = ("Reels Lab", "phone.sh", "scrcpy")


def log(msg):
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}", flush=True)


def adb(*a, timeout=30):
    return subprocess.run([ADB, *a], capture_output=True, text=True, timeout=timeout).stdout


# ── Screen reading ───────────────────────────────────────────────────────────

def dump():
    for _ in range(4):
        x = subprocess.run([ADB, "exec-out", "uiautomator", "dump", "/dev/tty"],
                           capture_output=True, timeout=30).stdout
        i, j = x.find(b"<?xml"), x.rfind(b"</hierarchy>")
        if i >= 0 and j > 0:
            try:
                return ET.fromstring(x[i:j + len(b"</hierarchy>")])
            except ET.ParseError:
                pass
        time.sleep(1)
    raise RuntimeError("couldn't read the phone screen")


def nodes():
    out = []
    for n in dump().iter("node"):
        b = list(map(int, re.findall(r"\d+", n.get("bounds", "")))) or [0, 0, 0, 0]
        out.append({"text": n.get("text", "").strip(), "desc": n.get("content-desc", "").strip(),
                    "res": n.get("resource-id", ""), "cls": n.get("class", ""), "b": b})
    return out


def find(ns, text=None, desc=None):
    return next((n for n in ns if (text is not None and n["text"] == text)
                 or (desc is not None and n["desc"] == desc)), None)


def tap(n):
    b = n["b"]
    adb("shell", "input", "tap", str((b[0] + b[2]) // 2), str((b[1] + b[3]) // 2))


def back():
    adb("shell", "input", "keyevent", "KEYCODE_BACK")
    time.sleep(1.2)


# ── Phone state ──────────────────────────────────────────────────────────────

def phone_busy():
    ps = subprocess.run(["ps", "-axo", "command"], capture_output=True, text=True).stdout
    me = str(Path(__file__).name)
    return [l for l in ps.splitlines() if any(p in l for p in BUSY_PATTERNS) and me not in l]


def phone_ready():
    if "\tdevice" not in adb("devices"):
        return "phone not connected"
    adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
    time.sleep(1)
    w = adb("shell", "dumpsys", "window")
    if re.search(r"(mDreamingLockscreen=true|isKeyguardShowing=true|mShowingLockscreen=true)", w):
        return "phone is locked"
    return None


def open_instagram():
    """Instagram's home feed, where the bottom tab bar is always present."""
    adb("shell", "am", "start", "-a", "android.intent.action.VIEW", "-d", "https://www.instagram.com/",
        "com.instagram.android")
    time.sleep(4)


def tab(ns, name):
    return next((n for n in ns if n["res"] == f"com.instagram.android:id/{name}"), None)


def current_account_and_switch(target):
    """Returns the account that was active before. Switches to `target` if needed."""
    open_instagram()
    prof = tab(nodes(), "profile_tab")
    if not prof:
        raise RuntimeError("couldn't find Instagram's profile tab")
    b = prof["b"]
    x, y = str((b[0] + b[2]) // 2), str((b[1] + b[3]) // 2)
    adb("shell", "input", "swipe", x, y, x, y, "900")      # long-press opens the account switcher
    time.sleep(2)
    ns = nodes()
    if not find(ns, text="Add Instagram account"):
        raise RuntimeError("account switcher didn't open")
    top = find(ns, text="Add Instagram account")["b"][1]
    names = [n for n in ns if re.fullmatch(r"[a-z0-9._]{2,30}", n["text"]) and n["b"][1] < top]
    names.sort(key=lambda n: n["b"][1])
    previous = names[0]["text"]                            # active account is listed first
    if previous != target:
        hit = find(ns, text=target)
        if not hit:
            back()
            raise RuntimeError(f"@{target} isn't signed in on the phone")
        tap(hit)
        time.sleep(4)
    else:
        back()
    return previous


def to_inbox():
    for _ in range(8):
        ns = nodes()
        if find(ns, text=ACCOUNT) and find(ns, text="Search or ask Meta AI"):
            return ns
        msg = tab(ns, "direct_tab")
        if msg and not find(ns, text="Message…"):
            tap(msg)
            time.sleep(2.5)
            continue
        back()
    raise RuntimeError("couldn't get to the @gravel DM inbox")


# ── Reading one creator ──────────────────────────────────────────────────────

DATE_RE = re.compile(r"^(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC|MON|TUE|WED|THU|FRI|SAT|SUN|"
                     r"TODAY|YESTERDAY)\b", re.I)
SKIP = {"Tap and hold to react", "Swipe up to turn on disappearing messages", "Message…", "Seen",
        "Delivered", "Sent", "Help keep Instagram a supportive place", "View profile", "View community"}


def read_thread(width):
    seen, order = set(), []
    for _ in range(10):
        batch = []
        for n in nodes():
            t = n["text"]
            if not t or t in SKIP or t.startswith("Remember to follow") or n["b"][1] < 230 \
                    or n["cls"].endswith("EditText"):
                continue
            if not re.search(r"\w", t):       # reactions like ❤
                continue
            if DATE_RE.match(t):
                batch.append(("date", t))
                continue
            x0, x1 = n["b"][0], n["b"][2]
            side = "me" if x0 > width * 0.25 and x1 > width * 0.9 else ("them" if x0 < width * 0.3 else "?")
            batch.append((side, t))
        fresh = [k for k in batch if k not in seen]
        if not fresh:
            break
        order = fresh + order
        seen.update(batch)
        adb("shell", "input", "swipe", "540", "700", "540", "1900", "400")
        time.sleep(1.5)
    return order


def check(handle, width):
    """None = couldn't tell (try again another night); [] = no thread; [..] = thread items."""
    tap(find(to_inbox(), text="Search or ask Meta AI"))
    time.sleep(1.2)
    adb("shell", "input", "text", handle)
    ns, more, hit = [], None, None
    for _ in range(8):
        time.sleep(2)
        ns = nodes()
        more = find(ns, text="More accounts")
        cutoff = more["b"][1] if more else 10 ** 6
        hit = next((n for n in ns if n["text"].lower() == handle.lower() and 230 < n["b"][1] < cutoff), None)
        if hit or more:
            break
    if not hit:
        # Existing chats are listed above "More accounts". If the results never loaded, don't guess.
        return [] if (more or find(ns, text="Ask Meta AI")) else None
    tap(hit)
    time.sleep(3.5)
    ns = nodes()
    if not find(ns, text="Message…") and not find(ns, desc="Audio call"):
        return None
    return read_thread(width)


# ── Turning a thread into messages for the app ───────────────────────────────

MON = {m: i + 1 for i, m in enumerate("JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split())}
DOW = {d: i for i, d in enumerate("MON TUE WED THU FRI SAT SUN".split())}
ADDR = re.compile(r"\b\d{1,6}\s+\w+.*\b(st|street|ave|avenue|rd|road|dr|drive|ln|lane|ct|court|blvd|way|pl|"
                  r"place|apt|unit|suite|hwy|circle|cir|trail|pkwy)\b|\b[A-Z]{2}\s+\d{5}\b|\b\d{5}(-\d{4})?\b", re.I)


def parse_date(s, now):
    s = s.upper().replace(" ", " ")
    tm = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", s)
    h, mi = (int(tm.group(1)) % 12 + (12 if tm.group(3) == "PM" else 0), int(tm.group(2))) if tm else (12, 0)
    m = re.match(r"([A-Z]{3})\w*\s+(\d{1,2})(?:,\s*(\d{4}))?", s)
    if m and m.group(1) in MON:
        y = int(m.group(3)) if m.group(3) else now.year
        d = datetime(y, MON[m.group(1)], int(m.group(2)), h, mi)
        return d.replace(year=y - 1) if not m.group(3) and d > now + timedelta(days=1) else d
    base = {"TODAY": 0, "YESTERDAY": 1}.get(s.split()[0]) if s.split() else None
    if base is None and s[:3] in DOW:
        base = (now.weekday() - DOW[s[:3]]) % 7 or 7
    if base is None:
        return None
    return (now - timedelta(days=base)).replace(hour=h, minute=mi, second=0, microsecond=0)


def to_messages(handle, thread, now):
    first = next((i for i, (k, _) in enumerate(thread) if k == "date"), None)
    if first is None:
        return [], False
    cur, out, addr = None, [], False
    for k, t in thread[first:]:
        if k == "date":
            cur = parse_date(t, now) or cur
            continue
        if k not in ("me", "them") or not cur:
            continue
        ts = (cur + timedelta(seconds=len(out) + 1)).strftime("%Y-%m-%d %H:%M:%S")
        out.append({"id": f"phone:{handle}:" + hashlib.sha1(t.encode()).hexdigest()[:12],
                    "text": t, "is_sender": k == "me", "timestamp": ts})
        addr = addr or (k == "them" and bool(ADDR.search(t)))
    return out, addr


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    dry = "--dry-run" in sys.argv or bool(args)
    env = bs.load_env()
    if args:
        todo = [{"id": None, "username": a} for a in args]
    else:
        todo = bs.app_call(env, "/api/sync/state").get("history_unchecked") or []
    if not todo:
        log("Nothing to check.")
        return
    busy = phone_busy()
    if busy:
        log(f"Skipped: another tool is using the phone ({busy[0][:80]}).")
        return
    why = phone_ready()
    if why:
        log(f"Skipped: {why}.")
        return
    width = int(re.findall(r"(\d+)x", adb("shell", "wm", "size"))[-1])
    open_instagram()
    previous = current_account_and_switch(ACCOUNT)
    log(f"Checking {min(len(todo), MAX_PER_RUN)} of {len(todo)} creators (phone was on @{previous}).")
    items, found = [], 0
    now = datetime.now()
    try:
        for c in todo[:MAX_PER_RUN]:
            if phone_busy():
                log("Stopping early: another tool started using the phone.")
                break
            try:
                th = check(c["username"], width)
            except Exception as e:      # one bad creator shouldn't end the run
                log(f"  @{c['username']}: error ({e}); will retry next run")
                continue
            if th is None:
                log(f"  @{c['username']}: couldn't tell; will retry next run")
                continue
            msgs, addr = to_messages(c["username"], th, now)
            found += bool(msgs)
            log(f"  @{c['username']}: {'thread, ' + str(len(msgs)) + ' messages' if msgs else 'no past DMs'}"
                f"{' (sent an address)' if addr else ''}")
            if c["id"]:
                items.append({"prospect_id": c["id"], "messages": msgs, "address_received": addr})
    finally:
        try:
            to_inbox()
            if previous != ACCOUNT:
                current_account_and_switch(previous)
                log(f"Switched the phone back to @{previous}.")
        except Exception as e:
            log(f"Couldn't restore the phone cleanly: {e}")
    if dry or not items:
        log(f"Done: {found} with past DMs. Nothing reported{' (dry run)' if dry else ''}.")
        return
    r = bs.app_call(env, "/api/sync/history", {"items": items})
    log(f"Reported: {r}")


if __name__ == "__main__":
    main()
