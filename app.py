"""
app.py — Gravel Prospect App (multi-user, SQLite-backed)

Run:  python3 -B app.py
Open: http://localhost:5001
"""

import os, re, json, sqlite3, hashlib, hmac, secrets, threading, yaml
from datetime import datetime
from pathlib import Path
from functools import wraps

import pandas as pd
from flask import (Flask, render_template_string, jsonify, request,
                   redirect, url_for, session, g)
from dotenv import load_dotenv
from werkzeug.security import generate_password_hash, check_password_hash

import outreach_agent as oa
import shipping
import pipeline

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "gravel-dev-secret-change-in-prod")

DB_PATH  = os.path.join(os.path.dirname(__file__), "data", "gravel.db")
RAW_PATH = os.path.join(os.path.dirname(__file__), "data", "raw_accounts.json")


# ── Database ──────────────────────────────────────────────────────────────────

def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=15)
        g.db.row_factory = sqlite3.Row
        # WAL mode is set once at init_db(); skip re-setting it here to avoid
        # blocking on write-lock while migrate.py is running.
    return g.db

@app.teardown_appcontext
def close_db(e=None):
    db = g.pop("db", None)
    if db: db.close()

def init_db():
    Path("data").mkdir(exist_ok=True)
    db = sqlite3.connect(DB_PATH)
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id            INTEGER PRIMARY KEY,
            email         TEXT UNIQUE NOT NULL,
            name          TEXT DEFAULT '',
            password_hash TEXT NOT NULL,
            created_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS prospects (
            id               INTEGER PRIMARY KEY,
            username         TEXT UNIQUE NOT NULL,
            full_name        TEXT DEFAULT '',
            bio              TEXT DEFAULT '',
            followers        INTEGER DEFAULT 0,
            following        INTEGER DEFAULT 0,
            posts_count      INTEGER DEFAULT 0,
            profile_url      TEXT DEFAULT '',
            source_brands_str TEXT DEFAULT '',
            score            REAL DEFAULT 0,
            ml_score         REAL DEFAULT 0,
            recent_images    TEXT DEFAULT '[]',
            excluded         TEXT DEFAULT '',
            created_at       TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS ratings (
            id          INTEGER PRIMARY KEY,
            prospect_id INTEGER REFERENCES prospects(id),
            user_id     INTEGER REFERENCES users(id),
            rating      INTEGER,
            updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(prospect_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS prospect_meta (
            prospect_id         INTEGER PRIMARY KEY REFERENCES prospects(id),
            notes               TEXT DEFAULT '',
            outreach_status     TEXT DEFAULT '',
            address_collected   TEXT DEFAULT '',
            product_sent        TEXT DEFAULT '',
            posted_about_gravel TEXT DEFAULT '',
            updated_at          TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS invitations (
            id          INTEGER PRIMARY KEY,
            email       TEXT NOT NULL,
            token       TEXT UNIQUE NOT NULL,
            invited_by  INTEGER REFERENCES users(id),
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            accepted_at TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS posts (
            id INTEGER PRIMARY KEY,
            prospect_id INTEGER REFERENCES prospects(id),
            shortcode TEXT UNIQUE NOT NULL,
            url TEXT DEFAULT '',
            type TEXT DEFAULT 'image',
            thumbnail TEXT DEFAULT '',
            caption TEXT DEFAULT '',
            likes INTEGER DEFAULT 0,
            comments INTEGER DEFAULT 0,
            video_views INTEGER DEFAULT 0,
            post_timestamp TIMESTAMP,
            scraped_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    # Migrate old ratings table if it has the old schema (prospect_id UNIQUE only)
    cols = [r[1] for r in db.execute("PRAGMA table_info(ratings)").fetchall()]
    if "user_id" not in cols:
        print("→ Migrating ratings table to per-user schema…")
        db.executescript("""
            ALTER TABLE ratings RENAME TO ratings_old;
            CREATE TABLE ratings (
                id          INTEGER PRIMARY KEY,
                prospect_id INTEGER REFERENCES prospects(id),
                user_id     INTEGER REFERENCES users(id),
                rating      INTEGER,
                updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(prospect_id, user_id)
            );
            INSERT INTO ratings (prospect_id, user_id, rating, updated_at)
            SELECT prospect_id,
                   COALESCE(rated_by, (SELECT id FROM users ORDER BY id LIMIT 1)),
                   rating, updated_at
            FROM ratings_old
            WHERE rating IS NOT NULL;
            INSERT OR IGNORE INTO prospect_meta
                (prospect_id, notes, outreach_status, address_collected,
                 product_sent, posted_about_gravel, updated_at)
            SELECT prospect_id, notes, outreach_status, address_collected,
                   product_sent, posted_about_gravel, updated_at
            FROM ratings_old;
            DROP TABLE ratings_old;
        """)
        print("✓ Migration done.")
    # Add excluded column if missing (existing DBs)
    pcols = [r[1] for r in db.execute("PRAGMA table_info(prospects)").fetchall()]
    if "excluded" not in pcols:
        db.execute("ALTER TABLE prospects ADD COLUMN excluded TEXT DEFAULT ''")
        print("→ Added excluded column to prospects.")
    # Not a great fit, but a big following: still gets the DM and a box whatever the rating
    if "big_reach" not in pcols:
        try:
            db.execute("ALTER TABLE prospects ADD COLUMN big_reach INTEGER DEFAULT 0")
        except sqlite3.OperationalError:
            pass  # the other web worker added it first
    oa.init_outreach_tables(db)
    shipping.init_tables(db)
    db.commit()
    db.close()


# ── Auth helpers ───────────────────────────────────────────────────────────────

def hash_pw(pw):
    # Salted scrypt (Werkzeug). Old accounts stored an unsalted SHA-256 hex digest;
    # those still verify below and get upgraded on their next successful login.
    return generate_password_hash(pw, method="scrypt")

def _is_legacy_hash(h):
    return isinstance(h, str) and len(h) == 64 and all(c in "0123456789abcdef" for c in h)

def verify_pw(stored, pw):
    if not stored:
        return False
    if _is_legacy_hash(stored):
        return hmac.compare_digest(stored, hashlib.sha256(pw.encode()).hexdigest())
    try:
        return check_password_hash(stored, pw)
    except ValueError:
        return False

def login_required(f):
    @wraps(f)
    def wrapped(*a, **kw):
        if "user_id" not in session:
            return redirect(url_for("login"))
        # If session exists but user was wiped (e.g. DB reset), clear and re-login
        if current_user() is None:
            session.clear()
            return redirect(url_for("login"))
        return f(*a, **kw)
    return wrapped

def current_user():
    if "user_id" not in session: return None
    return get_db().execute("SELECT * FROM users WHERE id=?", [session["user_id"]]).fetchone()


# ── Auth routes ────────────────────────────────────────────────────────────────

@app.route("/login", methods=["GET","POST"])
def login():
    error = ""
    if request.method == "POST":
        email = request.form.get("email","").strip().lower()
        pw    = request.form.get("password","")
        db    = get_db()
        user  = db.execute("SELECT * FROM users WHERE email=?", [email]).fetchone()
        if user and verify_pw(user["password_hash"], pw):
            if _is_legacy_hash(user["password_hash"]):
                db.execute("UPDATE users SET password_hash=? WHERE id=?", [hash_pw(pw), user["id"]])
                db.commit()
            session["user_id"] = user["id"]
            return redirect(url_for("index"))
        error = "Invalid email or password."
    return render_template_string(LOGIN_HTML, error=error)

@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))

@app.route("/register", methods=["GET","POST"])
def register():
    # Only allow if no users exist yet (first-run setup)
    db = get_db()
    count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    error = ""
    if request.method == "POST":
        name  = request.form.get("name","").strip()
        email = request.form.get("email","").strip().lower()
        pw    = request.form.get("password","")
        pw2   = request.form.get("password2","")
        if pw != pw2:
            error = "Passwords don't match."
        elif len(pw) < 6:
            error = "Password must be at least 6 characters."
        else:
            try:
                db.execute("INSERT INTO users (name,email,password_hash) VALUES (?,?,?)",
                           [name, email, hash_pw(pw)])
                db.commit()
                user = db.execute("SELECT * FROM users WHERE email=?", [email]).fetchone()
                session["user_id"] = user["id"]
                return redirect(url_for("index"))
            except sqlite3.IntegrityError:
                error = "That email is already registered."
    return render_template_string(REGISTER_HTML, error=error, first_run=(count==0))


# ── Main app routes ────────────────────────────────────────────────────────────

@app.route("/")
@login_required
def index():
    tab = request.args.get("tab", "discover")
    resp = app.make_response(render_template_string(APP_HTML, tab=tab, user=current_user()))
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
    resp.headers["Pragma"] = "no-cache"
    return resp

@app.route("/api/prospects")
@login_required
def api_prospects():
    db = get_db()
    # Only return prospects the current user hasn't rated yet
    rows = db.execute("""
        SELECT p.*
        FROM prospects p
        WHERE (p.excluded IS NULL OR p.excluded = '')
          AND NOT EXISTS (
            SELECT 1 FROM ratings r
            WHERE r.prospect_id = p.id AND r.user_id = ?
        )
        ORDER BY p.score DESC
    """, [session["user_id"]]).fetchall()
    result = []
    for row in rows:
        d = dict(row)
        d["recent_images"] = json.loads(d.get("recent_images") or "[]")
        d["rating"] = None
        result.append(d)
    return jsonify(result)

@app.route("/api/reviewed")
@login_required
def api_reviewed():
    try:
        db = get_db()
        users = db.execute("SELECT id, name, email FROM users ORDER BY created_at").fetchall()
        rows  = db.execute("""
            SELECT p.id AS pid, p.username, p.full_name, p.followers, p.profile_url,
                   p.source_brands_str, p.score, p.bio, p.big_reach,
                   m.notes, m.outreach_status, m.address_collected,
                   m.product_sent, m.posted_about_gravel,
                   r.user_id, r.rating
            FROM ratings r
            JOIN prospects p ON p.id = r.prospect_id
            LEFT JOIN prospect_meta m ON m.prospect_id = r.prospect_id
            WHERE r.rating IS NOT NULL AND r.rating > 0
              AND (p.excluded IS NULL OR p.excluded = '')
            ORDER BY p.username
        """).fetchall()

        # Pivot: one row per prospect, rating columns per user
        # Use string keys so JSON serialises cleanly
        prospects = {}
        for row in rows:
            u = row["username"]
            if u not in prospects:
                prospects[u] = {
                    "username": u,
                    "full_name": row["full_name"] or "",
                    "followers": row["followers"] or 0,
                    "profile_url": row["profile_url"] or "",
                    "source_brands_str": row["source_brands_str"] or "",
                    "_pid": row["pid"],
                    "score": float(row["score"] or 0),
                    "big_reach": bool(row["big_reach"]),
                    "notes": row["notes"] or "",
                    "outreach_status": row["outreach_status"] or "",
                    "ratings": {}
                }
            # Force string key so JSON round-trip is clean
            prospects[u]["ratings"][str(row["user_id"])] = row["rating"]

        # Compute average and sort by it
        via = oa.found_via(db, [{"id": p["_pid"], "source_brands_str": p["source_brands_str"]}
                                for p in prospects.values()])
        dms = oa.dm_summary(db, [p["_pid"] for p in prospects.values()])
        result = []
        for p in prospects.values():
            pid = p.pop("_pid")
            p["found_via"] = via.get(pid, [])
            p["dm"] = dms.get(pid)
            vals = [v for v in p["ratings"].values() if v]
            p["avg_rating"] = round(sum(vals)/len(vals), 1) if vals else 0
            result.append(p)
        result.sort(key=lambda x: x["avg_rating"], reverse=True)

        return jsonify({"users": [dict(u) for u in users], "prospects": result})
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({"error": str(e), "users": [], "prospects": []}), 500

@app.route("/api/rate", methods=["POST"])
@login_required
def api_rate():
    data = request.json
    username = data.get("username")
    rating   = data.get("rating")
    db = get_db()
    prospect = db.execute("SELECT id FROM prospects WHERE username=?", [username]).fetchone()
    if not prospect:
        return jsonify({"ok": False, "error": "unknown prospect"}), 404
    db.execute("""
        INSERT INTO ratings (prospect_id, user_id, rating, updated_at)
        VALUES (?,?,?,CURRENT_TIMESTAMP)
        ON CONFLICT(prospect_id, user_id) DO UPDATE SET
          rating=excluded.rating, updated_at=CURRENT_TIMESTAMP
    """, [prospect["id"], session["user_id"], rating])
    if data.get("big_reach"):
        db.execute("UPDATE prospects SET big_reach=1 WHERE id=?", [prospect["id"]])
    db.commit()
    if isinstance(rating, (int, float)) and rating >= 1:
        oa.auto_draft_async(DB_PATH, prospect["id"])
    return jsonify({"ok": True})

# ── Add a creator by pasting their Instagram link ─────────
_IG_UA = {"User-Agent": "facebookexternalhit/1.1"}
_IG_SKIP = {"p", "reel", "reels", "tv", "share", "stories", "explore", "accounts", "s", ""}

def _ig_user_from_path(url):
    m = re.search(r"instagram\.com/([^/?#]+)/?([^/?#]*)", url)
    if not m:
        return None
    first, second = m.group(1).lower(), m.group(2).lower()
    if first in _IG_SKIP:
        return None
    if first == "stories":
        return second or None
    return first

def ig_username_from_input(text):
    """@handle, a profile link, a reel/post link or an instagram.com/share link -> username."""
    import requests
    t = (text or "").strip()
    if not t:
        return None
    if "instagram.com" not in t:
        u = t.lstrip("@").strip().lower()
        return u if re.fullmatch(r"[a-z0-9._]{1,30}", u) else None
    if not t.startswith("http"):
        t = "https://" + t
    m = re.search(r"instagram\.com/stories/([^/?#]+)", t)
    if m:
        return m.group(1).lower()
    u = _ig_user_from_path(t)
    if u:
        return u
    try:
        r = requests.get(t, headers=_IG_UA, timeout=10, allow_redirects=True)
    except Exception:
        return None
    u = _ig_user_from_path(r.url)
    if u:
        return u
    m = (re.search(r'og:url" content="https://www\.instagram\.com/([^/"]+)/', r.text)
         or re.search(r"\(&#064;([A-Za-z0-9._]{1,30})\)", r.text)
         or re.search(r"\(@([A-Za-z0-9._]{1,30})\)", r.text))
    return m.group(1).lower() if m else None

def _ig_num(s):
    s = s.replace(",", "").strip().upper()
    mult = 1
    if s.endswith("K"): mult, s = 1000, s[:-1]
    elif s.endswith("M"): mult, s = 1000000, s[:-1]
    try:
        return int(float(s) * mult)
    except ValueError:
        return 0

def ig_profile_basics(username):
    """Best effort: follower/following/post counts and name from the public profile page."""
    import requests, html as _html
    out = {}
    try:
        r = requests.get("https://www.instagram.com/" + username + "/", headers=_IG_UA, timeout=10)
        text = _html.unescape(r.text)
        m = re.search(r"([\d.,]+[KM]?) Followers, ([\d.,]+[KM]?) Following, ([\d.,]+[KM]?) Posts", text)
        if m:
            out.update(followers=_ig_num(m.group(1)), following=_ig_num(m.group(2)), posts_count=_ig_num(m.group(3)))
        m = re.search(r'og:title" content="([^"]*?) \(@', text)
        if m:
            out["full_name"] = m.group(1).strip()[:100]
    except Exception:
        pass
    return out

@app.route("/api/add-by-link", methods=["POST"])
@login_required
def api_add_by_link():
    d = request.json or {}
    try:
        rating = int(d.get("rating") or 0)
    except (TypeError, ValueError):
        rating = 0
    if rating < 1 or rating > 5:
        return jsonify({"ok": False, "error": "Pick a rating from 1 to 5."}), 400
    username = ig_username_from_input(d.get("url"))
    if not username:
        return jsonify({"ok": False, "error": "Couldn't find an Instagram username in that link."}), 400
    db = get_db()
    row = db.execute("SELECT id, full_name, followers FROM prospects WHERE username=?", [username]).fetchone()
    created = False
    if not row:
        info = ig_profile_basics(username)
        db.execute("""INSERT INTO prospects (username, full_name, bio, followers, following, posts_count,
                      profile_url, source_brands_str, recent_images) VALUES (?,?,?,?,?,?,?,?,?)""",
                   [username, info.get("full_name", ""), "", info.get("followers", 0), info.get("following", 0),
                    info.get("posts_count", 0), "https://www.instagram.com/" + username + "/", "added by hand", "[]"])
        row = db.execute("SELECT id, full_name, followers FROM prospects WHERE username=?", [username]).fetchone()
        created = True
    db.execute("""INSERT INTO ratings (prospect_id, user_id, rating, updated_at) VALUES (?,?,?,CURRENT_TIMESTAMP)
                  ON CONFLICT(prospect_id, user_id) DO UPDATE SET rating=excluded.rating, updated_at=CURRENT_TIMESTAMP""",
               [row["id"], session["user_id"], rating])
    if d.get("big_reach"):
        db.execute("UPDATE prospects SET big_reach=1 WHERE id=?", [row["id"]])
    db.commit()
    oa.auto_draft_async(DB_PATH, row["id"])
    return jsonify({"ok": True, "username": username, "full_name": row["full_name"] or "",
                    "followers": row["followers"] or 0, "created": created, "rating": rating,
                    "big_reach": bool(d.get("big_reach"))})


@app.route("/api/update_row", methods=["POST"])
@login_required
def api_update_row():
    """Update outreach fields from the Reviewed tab."""
    data     = request.json
    username = data.get("username")
    field    = data.get("field")
    value    = data.get("value")
    rating_fields = {"rating"}
    meta_fields   = {"notes","outreach_status","address_collected","product_sent","posted_about_gravel"}
    if field not in rating_fields | meta_fields:
        return jsonify({"ok": False}), 400
    db = get_db()
    prospect = db.execute("SELECT id FROM prospects WHERE username=?", [username]).fetchone()
    if not prospect:
        return jsonify({"ok": False}), 404
    if field in rating_fields:
        db.execute(f"""
            INSERT INTO ratings (prospect_id, user_id, {field}, updated_at)
            VALUES (?,?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(prospect_id, user_id) DO UPDATE SET
              {field}=excluded.{field}, updated_at=CURRENT_TIMESTAMP
        """, [prospect["id"], session["user_id"], value])
    else:
        db.execute(f"""
            INSERT INTO prospect_meta (prospect_id, {field}, updated_at)
            VALUES (?,?,CURRENT_TIMESTAMP)
            ON CONFLICT(prospect_id) DO UPDATE SET
              {field}=excluded.{field}, updated_at=CURRENT_TIMESTAMP
        """, [prospect["id"], value])
    db.commit()
    return jsonify({"ok": True})

@app.route("/api/big-reach", methods=["POST"])
@login_required
def api_big_reach():
    """Turn "big following, send anyway" on or off for a rated creator."""
    d = request.json or {}
    db = get_db()
    row = db.execute("SELECT id FROM prospects WHERE username=?", [d.get("username")]).fetchone()
    if not row:
        return jsonify({"ok": False, "error": "unknown prospect"}), 404
    on = 1 if d.get("on") else 0
    db.execute("UPDATE prospects SET big_reach=? WHERE id=?", [on, row["id"]])
    if not on:
        # Take back an automatic first DM that hasn't gone out, if the rating alone wouldn't earn it
        avg = db.execute("SELECT AVG(rating) FROM ratings WHERE prospect_id=? AND rating>0", [row["id"]]).fetchone()[0] or 0
        if avg < oa.get_playbook(db)["min_rating"]:
            db.execute("""DELETE FROM outreach_messages WHERE prospect_id=? AND status='queued'
                          AND source='auto-stock'""", [row["id"]])
    db.commit()
    if on:
        oa.auto_draft_async(DB_PATH, row["id"])
    return jsonify({"ok": True, "big_reach": bool(on)})

@app.route("/api/exclude", methods=["POST"])
@login_required
def api_exclude():
    """Mark a prospect as excluded (brand/event/not relevant) — hidden from all queues."""
    data     = request.json
    username = data.get("username")
    reason   = data.get("reason", "brand")
    db = get_db()
    db.execute("UPDATE prospects SET excluded=? WHERE username=?", [reason, username])
    db.commit()
    return jsonify({"ok": True})

scrape_status = {"running": False, "stage": "", "pct": 0, "error": ""}

ANALYSIS_STATUS_PATH = os.path.join(os.path.dirname(__file__), "data", "analysis_status.json")

def _read_analysis_status():
    try:
        return json.loads(Path(ANALYSIS_STATUS_PATH).read_text())
    except Exception:
        return {"running": False, "stage": "", "pct": 0, "error": ""}

def _write_analysis_status(d):
    Path(os.path.dirname(ANALYSIS_STATUS_PATH)).mkdir(exist_ok=True)
    Path(ANALYSIS_STATUS_PATH).write_text(json.dumps(d))

@app.route("/api/scrape", methods=["POST"])
@login_required
def api_scrape():
    base = os.path.dirname(__file__)

    def run_pipeline():
        scrape_status.update({"running": True, "pct": 0, "stage": "Starting…", "error": ""})
        try:
            import sys
            sys.path.insert(0, base)
            from scrape import run as run_scrape

            def on_progress(stage, pct):
                scrape_status.update({"stage": stage, "pct": pct})

            run_scrape(status_callback=on_progress)
            scrape_status.update({"running": False, "stage": "Done! New creators are ready.", "pct": 100})
            print("✅ Pipeline complete.")
        except Exception as e:
            import traceback; traceback.print_exc()
            scrape_status.update({"running": False, "stage": "Error", "pct": 0, "error": str(e)})
            print(f"❌ Pipeline error: {e}")

    if scrape_status["running"]:
        return jsonify({"ok": False, "error": "Already running"})
    threading.Thread(target=run_pipeline, daemon=True).start()
    return jsonify({"ok": True})

@app.route("/api/scrape/status")
@login_required
def api_scrape_status():
    return jsonify(scrape_status)


@app.route("/api/analysis/fetch", methods=["POST"])
@login_required
def api_analysis_fetch():
    if _read_analysis_status()["running"]:
        return jsonify({"ok": False, "error": "Already running"})

    db = get_db()
    # Get usernames of prospects rated >= 4 by any user
    rows = db.execute("""
        SELECT DISTINCT p.username, p.id
        FROM prospects p
        JOIN ratings r ON r.prospect_id = p.id
        WHERE r.rating >= 4
          AND (p.excluded IS NULL OR p.excluded = '')
    """).fetchall()
    usernames = [r["username"] for r in rows]

    if not usernames:
        return jsonify({"ok": False, "error": "No accounts rated 4 or 5 yet"})

    # Use same token loading as scrape.py
    apify_token = os.environ.get("APIFY_API_TOKEN")
    if not apify_token:
        for key, val in os.environ.items():
            if "apify" in key.lower() and val and len(val) > 10:
                apify_token = val
                break
    if not apify_token:
        return jsonify({"ok": False, "error": "Apify API key not found. Add APIFY_API_TOKEN in Railway Variables."})

    def run_fetch():
        _write_analysis_status({"running": True, "stage": f"Fetching posts for {len(usernames)} creators…", "pct": 5, "error": ""})
        try:
            from apify_client import ApifyClient
            client = ApifyClient(apify_token)

            batch_size = 20
            all_posts = []
            for i in range(0, len(usernames), batch_size):
                batch = usernames[i:i+batch_size]
                pct = 5 + int((i / len(usernames)) * 85)
                _write_analysis_status({"running": True, "stage": f"Scraping batch {i//batch_size + 1}… ({i+len(batch)}/{len(usernames)} accounts)", "pct": pct, "error": ""})
                profile_urls = [f"https://www.instagram.com/{u}/" for u in batch]
                run = client.actor("apify/instagram-scraper").call(run_input={
                    "directUrls": profile_urls,
                    "resultsType": "posts",
                    "resultsLimit": 30,
                })
                for item in client.dataset(run["defaultDatasetId"]).iterate_items():
                    all_posts.append(item)

            _write_analysis_status({"running": True, "stage": "Saving posts to database…", "pct": 92, "error": ""})

            db2 = sqlite3.connect(DB_PATH, timeout=15)
            db2.row_factory = sqlite3.Row
            inserted = 0
            skipped_no_prospect = 0
            for post in all_posts:
                username = (post.get("ownerUsername") or post.get("username", "")).lower().strip()
                if not username:
                    continue
                prospect = db2.execute("SELECT id FROM prospects WHERE username=?", [username]).fetchone()
                if not prospect:
                    skipped_no_prospect += 1
                    continue
                shortcode = post.get("shortCode") or post.get("id", "")
                if not shortcode:
                    continue
                caption = (post.get("caption") or post.get("alt") or "")[:300]
                raw_ts = post.get("timestamp") or post.get("takenAtTimestamp")
                if isinstance(raw_ts, (int, float)) and raw_ts > 0:
                    from datetime import datetime as _dt
                    timestamp = _dt.utcfromtimestamp(raw_ts).strftime('%Y-%m-%d %H:%M:%S')
                elif isinstance(raw_ts, str) and raw_ts:
                    timestamp = raw_ts[:19].replace('T', ' ')
                else:
                    timestamp = None
                try:
                    db2.execute("""
                        INSERT INTO posts (prospect_id, shortcode, url, type, thumbnail,
                            caption, likes, comments, video_views, post_timestamp)
                        VALUES (?,?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(shortcode) DO UPDATE SET
                            likes=excluded.likes, comments=excluded.comments,
                            video_views=excluded.video_views, scraped_at=CURRENT_TIMESTAMP
                    """, [
                        prospect["id"], shortcode,
                        post.get("url") or f"https://www.instagram.com/p/{shortcode}/",
                        post.get("type", "image"),
                        post.get("displayUrl") or post.get("thumbnailUrl") or "",
                        caption,
                        post.get("likesCount") or post.get("likes") or 0,
                        post.get("commentsCount") or post.get("comments") or 0,
                        post.get("videoViewCount") or post.get("videoViews") or 0,
                        timestamp,
                    ])
                    inserted += 1
                except Exception:
                    pass
            db2.commit()
            db2.close()
            detail = f"{len(all_posts)} scraped, {inserted} saved"
            if skipped_no_prospect:
                detail += f", {skipped_no_prospect} unmatched"
            _write_analysis_status({"running": False, "stage": f"Done — {detail}.", "pct": 100, "error": ""})
        except Exception as e:
            _write_analysis_status({"running": False, "stage": "", "pct": 0, "error": str(e)})

    threading.Thread(target=run_fetch, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/analysis/status")
@login_required
def api_analysis_status():
    return jsonify(_read_analysis_status())


@app.route("/api/analysis")
@login_required
def api_analysis():
    try:
        min_rating = float(request.args.get("min_rating", 4))
        sort_col   = request.args.get("sort", "video_views")
        days       = int(request.args.get("days", 180))

        if sort_col not in ("video_views", "likes", "comments"):
            sort_col = "video_views"

        db = get_db()

        # Date filter — include posts with NULL timestamps (no date info)
        date_filter = ""
        if days > 0:
            date_filter = f"AND (po.post_timestamp IS NULL OR po.post_timestamp >= datetime('now', '-{days} days'))"

        rows = db.execute(f"""
            SELECT p.username, p.full_name, p.followers, p.profile_url,
                   AVG(r.rating) as avg_rating,
                   po.shortcode, po.url, po.type, po.thumbnail, po.caption,
                   po.likes, po.comments, po.video_views, po.post_timestamp
            FROM prospects p
            JOIN ratings r ON r.prospect_id = p.id
            JOIN posts po ON po.prospect_id = p.id
            WHERE r.rating >= ?
              AND (p.excluded IS NULL OR p.excluded = '')
              {date_filter}
            GROUP BY p.username, po.shortcode
            HAVING avg_rating >= ?
            ORDER BY po.{sort_col} DESC
        """, [min_rating, min_rating]).fetchall()

        # Group by account
        accounts = {}
        for row in rows:
            u = row["username"]
            if u not in accounts:
                accounts[u] = {
                    "username": u,
                    "full_name": row["full_name"] or "",
                    "followers": row["followers"] or 0,
                    "profile_url": row["profile_url"] or "",
                    "avg_rating": round(float(row["avg_rating"] or 0), 1),
                    "posts": [],
                    "top_metric": 0,
                }
            post = {
                "shortcode": row["shortcode"],
                "url": row["url"],
                "type": row["type"],
                "thumbnail": row["thumbnail"],
                "caption": row["caption"],
                "likes": row["likes"] or 0,
                "comments": row["comments"] or 0,
                "video_views": row["video_views"] or 0,
                "post_timestamp": row["post_timestamp"],
            }
            accounts[u]["posts"].append(post)
            metric = post[sort_col]
            if metric > accounts[u]["top_metric"]:
                accounts[u]["top_metric"] = metric

        # Sort accounts by their best post's metric, limit posts per account to 6
        result = sorted(accounts.values(), key=lambda x: x["top_metric"], reverse=True)
        for acc in result:
            acc["posts"] = acc["posts"][:6]
            del acc["top_metric"]

        # Always include total_posts count for debugging empty-state message
        total_posts = db.execute("SELECT COUNT(*) FROM posts").fetchone()[0]
        if result:
            return jsonify(result)
        else:
            return jsonify({"error": None, "total_posts": total_posts, "length": 0})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


CONFIG_PATH = os.path.join(os.path.dirname(__file__), "config.yaml")

@app.route("/api/config", methods=["GET"])
@login_required
def api_config_get():
    with open(CONFIG_PATH) as f:
        cfg = yaml.safe_load(f)
    default_statuses = ["contacted","interested","not interested","address requested","address received","shipped","posted"]
    return jsonify({
        "target_brands":       cfg.get("target_brands", []),
        "min_followers":       cfg.get("min_followers", 300),
        "max_followers":       cfg.get("max_followers", 999999),
        "posts_per_brand":     cfg.get("posts_per_brand", 500),
        "min_engagement_rate": cfg.get("min_engagement_rate", 0.01),
        "outreach_statuses":   cfg.get("outreach_statuses", default_statuses),
    })

@app.route("/api/config", methods=["POST"])
@login_required
def api_config_save():
    data = request.json
    with open(CONFIG_PATH) as f:
        cfg = yaml.safe_load(f)
    cfg["target_brands"]       = data.get("target_brands", cfg.get("target_brands", []))
    cfg["min_followers"]       = int(data.get("min_followers", cfg.get("min_followers", 300)))
    cfg["max_followers"]       = int(data.get("max_followers", cfg.get("max_followers", 999999)))
    cfg["posts_per_brand"]     = int(data.get("posts_per_brand", cfg.get("posts_per_brand", 500)))
    cfg["min_engagement_rate"] = float(data.get("min_engagement_rate", cfg.get("min_engagement_rate", 0.01)))
    cfg["outreach_statuses"]   = data.get("outreach_statuses", cfg.get("outreach_statuses", []))
    with open(CONFIG_PATH, "w") as f:
        yaml.dump(cfg, f, default_flow_style=False, allow_unicode=True)
    return jsonify({"ok": True})

@app.route("/api/users", methods=["GET"])
@login_required
def api_users():
    db = get_db()
    users = db.execute("SELECT id, name, email, created_at FROM users ORDER BY created_at").fetchall()
    return jsonify([dict(u) for u in users])

@app.route("/api/invite_user", methods=["POST"])
@login_required
def api_invite_user():
    data  = request.json
    email = data.get("email","").strip().lower()
    if not email:
        return jsonify({"ok": False, "error": "Email required"}), 400
    db = get_db()
    # Don't invite someone already on the team
    existing = db.execute("SELECT id FROM users WHERE email=?", [email]).fetchone()
    if existing:
        return jsonify({"ok": False, "error": "That email is already on the team"}), 400
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO invitations (email, token, invited_by) VALUES (?,?,?)",
               [email, token, session["user_id"]])
    db.commit()
    base = request.host_url.rstrip("/")
    invite_url = f"{base}/invite/{token}"
    return jsonify({"ok": True, "invite_url": invite_url})

@app.route("/invite/<token>", methods=["GET","POST"])
def accept_invite(token):
    db = get_db()
    invite = db.execute(
        "SELECT * FROM invitations WHERE token=? AND accepted_at IS NULL", [token]
    ).fetchone()
    if not invite:
        return render_template_string(INVITE_INVALID_HTML)
    if request.method == "POST":
        name = request.form.get("name","").strip()
        pw   = request.form.get("password","")
        pw2  = request.form.get("password2","")
        error = None
        if not pw or len(pw) < 6:
            error = "Password must be at least 6 characters."
        elif pw != pw2:
            error = "Passwords don't match."
        if not error:
            try:
                db.execute("INSERT INTO users (name,email,password_hash) VALUES (?,?,?)",
                           [name, invite["email"], hash_pw(pw)])
                db.execute("UPDATE invitations SET accepted_at=CURRENT_TIMESTAMP WHERE token=?", [token])
                db.commit()
                user = db.execute("SELECT * FROM users WHERE email=?", [invite["email"]]).fetchone()
                session["user_id"] = user["id"]
                return redirect(url_for("index"))
            except sqlite3.IntegrityError:
                error = "That email is already registered."
        return render_template_string(INVITE_HTML, email=invite["email"], error=error)
    return render_template_string(INVITE_HTML, email=invite["email"], error=None)

@app.route("/api/remove_user", methods=["POST"])
@login_required
def api_remove_user():
    data = request.json
    user_id = data.get("id")
    if user_id == session["user_id"]:
        return jsonify({"ok": False, "error": "You can't remove yourself"}), 400
    db = get_db()
    db.execute("DELETE FROM users WHERE id=?", [user_id])
    db.commit()
    return jsonify({"ok": True})


@app.route("/admin/import-db", methods=["GET","POST"])
def admin_import_db():
    """One-time endpoint to upload local DB to Railway. Protected by IMPORT_SECRET env var."""
    secret = os.environ.get("IMPORT_SECRET", "")
    if not secret:
        return "IMPORT_SECRET not set", 403
    if request.method == "GET":
        return f'''<html><body style="font-family:sans-serif;padding:40px">
            <h2>Upload Database</h2>
            <form method="post" enctype="multipart/form-data">
                <input name="secret" type="password" placeholder="Secret" style="padding:8px;margin-bottom:12px;display:block;width:300px">
                <input name="db" type="file" accept=".db" style="margin-bottom:12px;display:block">
                <button type="submit" style="padding:10px 24px;background:#111;color:white;border:none;border-radius:6px;cursor:pointer">Upload</button>
            </form></body></html>'''
    if request.form.get("secret") != secret:
        return "Wrong secret", 403
    f = request.files.get("db")
    if not f:
        return "No file", 400
    Path("data").mkdir(exist_ok=True)
    f.save(DB_PATH)
    return "<h2 style='font-family:sans-serif;padding:40px'>✅ Database uploaded! <a href='/'>Go to app</a></h2>"


@app.route("/admin/reset-password", methods=["GET","POST"])
def admin_reset_password():
    secret = os.environ.get("IMPORT_SECRET", "")
    if not secret:
        return "IMPORT_SECRET not set", 403
    style = "font-family:sans-serif;padding:40px"
    if request.method == "GET":
        return f'''<html><body style="{style}">
            <h2>Reset Password</h2>
            <form method="post">
                <input name="secret" type="password" placeholder="Admin secret" style="padding:8px;margin-bottom:12px;display:block;width:300px"><br>
                <input name="email" type="email" placeholder="Email address" style="padding:8px;margin-bottom:12px;display:block;width:300px"><br>
                <input name="password" type="password" placeholder="New password" style="padding:8px;margin-bottom:12px;display:block;width:300px"><br>
                <button type="submit" style="padding:10px 24px;background:#111;color:white;border:none;border-radius:6px;cursor:pointer">Reset Password</button>
            </form></body></html>'''
    if request.form.get("secret") != secret:
        return "Wrong secret", 403
    email = request.form.get("email","").strip().lower()
    pw    = request.form.get("password","")
    db = get_db()
    user = db.execute("SELECT id FROM users WHERE email=?", [email]).fetchone()
    if not user:
        # Create the user if they don't exist
        db.execute("INSERT INTO users (email, password_hash) VALUES (?,?)", [email, hash_pw(pw)])
    else:
        db.execute("UPDATE users SET password_hash=? WHERE email=?", [hash_pw(pw), email])
    db.commit()
    return f"<h2 style='{style}'>✅ Password set for {email}. <a href='/login'>Go to login</a></h2>"


# ── Outreach agent ────────────────────────────────────────────────────────────

@app.route("/api/outreach/queue")
@login_required
def api_outreach_queue():
    return jsonify(oa.build_queue(get_db()))

@app.route("/api/outreach/draft", methods=["POST"])
@login_required
def api_outreach_draft():
    data = request.json or {}
    try:
        d = oa.draft_for(get_db(), username=data.get("username"),
                         guidance=str(data.get("guidance", ""))[:1000],
                         user_id=session["user_id"])
        return jsonify({"ok": True, **d})
    except oa.AgentError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/outreach/manual", methods=["POST"])
@login_required
def api_outreach_manual():
    try:
        return jsonify({"ok": True, **oa.start_manual(get_db(), (request.json or {}).get("username"),
                                                       session["user_id"])})
    except oa.AgentError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/outreach/sent", methods=["POST"])
@login_required
def api_outreach_sent():
    data = request.json or {}
    try:
        status = oa.mark_sent(get_db(), data.get("id"), data.get("text", ""), session["user_id"])
        return jsonify({"ok": True, "new_status": status})
    except oa.AgentError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/outreach/skip", methods=["POST"])
@login_required
def api_outreach_skip():
    oa.skip(get_db(), (request.json or {}).get("id"))
    return jsonify({"ok": True})

@app.route("/api/outreach/send_beeper", methods=["POST"])
@login_required
def api_outreach_send_beeper():
    data = request.json or {}
    try:
        oa.queue_send(get_db(), data.get("id"), data.get("text", ""), session["user_id"])
        return jsonify({"ok": True})
    except oa.AgentError as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.route("/api/outreach/unqueue", methods=["POST"])
@login_required
def api_outreach_unqueue():
    oa.unqueue(get_db(), (request.json or {}).get("id"))
    return jsonify({"ok": True})


# ── Beeper sync (called by tools/beeper_sync.py on Lance's Mac) ───────────────

def sync_auth(f):
    @wraps(f)
    def wrapped(*a, **kw):
        secret = os.environ.get("SYNC_SECRET", "")
        given = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
        if len(secret) < 24 or not hmac.compare_digest(secret, given):
            return jsonify({"error": "not found"}), 404
        return f(*a, **kw)
    return wrapped

@app.route("/api/sync/state")
@sync_auth
def api_sync_state():
    return jsonify(oa.sync_state(get_db()))

@app.route("/api/sync/report", methods=["POST"])
@sync_auth
def api_sync_report():
    return jsonify(oa.sync_report(get_db(), request.json or {}))


@app.route("/api/sync/candidates")
@sync_auth
def api_sync_candidates():
    """Read-only list of rated creators for the Mac helper to plan outreach batches."""
    db = get_db()
    rows = db.execute("""
        SELECT p.id, p.username, p.full_name, p.followers, p.bio, p.source_brands_str,
               COALESCE(p.big_reach, 0) AS big_reach,
               ROUND(AVG(r.rating), 2) AS avg_rating, COUNT(r.rating) AS n_ratings,
               COALESCE(m.outreach_status, '') AS outreach_status,
               COALESCE(m.address_collected, '') AS address_collected,
               COALESCE(m.product_sent, '') AS product_sent,
               COALESCE(b.chat_id, '') AS chat_id,
               h.found AS history_found,
               (SELECT COUNT(*) FROM outreach_messages o WHERE o.prospect_id = p.id) AS app_messages
        FROM prospects p
        JOIN ratings r ON r.prospect_id = p.id AND r.rating > 0
        LEFT JOIN prospect_meta m ON m.prospect_id = p.id
        LEFT JOIN beeper_chats b ON b.prospect_id = p.id
        LEFT JOIN history_checks h ON h.prospect_id = p.id
        WHERE (p.excluded IS NULL OR p.excluded = '')
        GROUP BY p.id ORDER BY avg_rating DESC, p.score DESC
    """).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["recent_captions"] = [c[0][:200] for c in db.execute(
            "SELECT caption FROM posts WHERE prospect_id=? ORDER BY post_timestamp DESC LIMIT 3",
            [r["id"]])]
        out.append(d)
    return jsonify({"creators": out})


# ── Shipping (care packages) ─────────────────────────────────────────────────

def _ids_arg():
    return [int(x) for x in (request.args.get("ids") or "").split(",") if x.strip().isdigit()]


@app.route("/api/shipping")
@login_required
def api_shipping():
    return jsonify(shipping.listing(get_db()))


@app.route("/api/shipping/config", methods=["POST"])
@login_required
def api_shipping_config():
    return jsonify(shipping.save_config(get_db(), request.json or {}))


@app.route("/api/shipping/<int:pid>", methods=["POST"])
@login_required
def api_shipping_update(pid):
    try:
        return jsonify(shipping.update(get_db(), pid, request.json or {}))
    except ValueError as e:
        return jsonify({"error": str(e)}), 404


@app.route("/api/pipeline")
@login_required
def api_pipeline():
    return jsonify(pipeline.compute(get_db()))


@app.route("/api/sync/auto-dm", methods=["POST"])
@sync_auth
def api_sync_auto_dm():
    d = request.json or {}
    pb = oa.save_playbook(get_db(), {k: d[k] for k in ("auto_first_dm", "min_rating") if k in d})
    return jsonify({"auto_first_dm": pb["auto_first_dm"], "min_rating": pb["min_rating"]})


@app.route("/api/sync/pipeline")
@sync_auth
def api_sync_pipeline():
    return jsonify(pipeline.compute(get_db()))


@app.route("/api/shipping/drop", methods=["POST"])
@login_required
def api_shipping_drop():
    d = request.json or {}
    try:
        return jsonify(shipping.send_drop(get_db(), [int(x) for x in d.get("ids") or []], d.get("products") or []))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/shipping/pirateship.csv")
@login_required
def api_shipping_csv():
    from flask import Response
    return Response(shipping.pirateship_csv(get_db(), _ids_arg()), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=gravel-pirateship.csv"})


@app.route("/shipping/packing-list")
@login_required
def shipping_packing_list():
    rows = shipping.packing_rows(get_db(), _ids_arg())
    return render_template_string(PACKING_HTML, rows=rows, today=datetime.now().strftime("%b %d, %Y"))


@app.route("/api/sync/addresses", methods=["POST"])
@sync_auth
def api_sync_addresses():
    """Backfill: file addresses that arrived before address detection existed.
    items: [{username, text, received_at, thank}]"""
    db = get_db()
    out = []
    for it in (request.json or {}).get("items") or []:
        row = db.execute("SELECT id FROM prospects WHERE username=?", [str(it.get("username", "")).lstrip("@")]).fetchone()
        if not row:
            out.append({"username": it.get("username"), "result": "unknown creator"})
            continue
        parsed = it.get("parsed") if isinstance(it.get("parsed"), dict) else None
        if parsed:
            parsed = {"is_address": True, **{k: str(parsed.get(k) or "") for k in shipping._FIELDS}}
        r = shipping.record(db, row["id"], it.get("text", ""), it.get("received_at"), bool(it.get("thank")),
                            parsed=parsed)
        db.commit()
        out.append({"username": it.get("username"), "result": r and {k: r[k] for k in (
            "status", "name", "city", "state", "country", "note", "thanks_queued")}})
    return jsonify(out)


@app.route("/api/sync/add-creator", methods=["POST"])
@sync_auth
def api_sync_add_creator():
    """Add a creator Lance found himself, with his rating.
    {username, full_name, followers, following, posts_count, bio, image, rating, rater_name}"""
    d = request.json or {}
    username = str(d.get("username", "")).strip().lstrip("@").lower()
    if not re.fullmatch(r"[a-z0-9._]{1,30}", username):
        return jsonify({"error": "bad username"}), 400
    db = get_db()
    row = db.execute("SELECT id FROM prospects WHERE username=?", [username]).fetchone()
    if not row:
        db.execute("""INSERT INTO prospects (username, full_name, bio, followers, following, posts_count,
                      profile_url, source_brands_str, recent_images) VALUES (?,?,?,?,?,?,?,?,?)""",
                   [username, str(d.get("full_name") or "")[:100], str(d.get("bio") or "")[:500],
                    int(d.get("followers") or 0), int(d.get("following") or 0), int(d.get("posts_count") or 0),
                    "https://www.instagram.com/" + username + "/", "added by hand",
                    json.dumps([d["image"]] if d.get("image") else [])])
        row = db.execute("SELECT id FROM prospects WHERE username=?", [username]).fetchone()
        created = True
    else:
        created = False
    rating = d.get("rating")
    rater = None
    if rating:
        rater = db.execute("SELECT id, name FROM users WHERE name LIKE ? ORDER BY id LIMIT 1",
                           [str(d.get("rater_name") or "Lance") + "%"]).fetchone()
        if not rater:
            return jsonify({"error": "no such user"}), 400
        db.execute("""INSERT INTO ratings (prospect_id, user_id, rating, updated_at) VALUES (?,?,?,CURRENT_TIMESTAMP)
                      ON CONFLICT(prospect_id, user_id) DO UPDATE SET rating=excluded.rating, updated_at=CURRENT_TIMESTAMP""",
                   [row["id"], rater["id"], int(rating)])
    db.commit()
    return jsonify({"prospect_id": row["id"], "created": created, "rated_by": rater and rater["name"]})


@app.route("/api/sync/add-prospects", methods=["POST"])
@sync_auth
def api_sync_add_prospects():
    """Bulk-add leads to the rating queue. Skips usernames already in the app (never touches them).
    {source: "follows @gravel", items: [{username, full_name, followers, following, posts_count, bio, score}]}"""
    d = request.json or {}
    source = str(d.get("source") or "added by hand")[:100]
    db = get_db()
    added, skipped = [], []
    for it in d.get("items") or []:
        username = str(it.get("username", "")).strip().lstrip("@").lower()
        if not re.fullmatch(r"[a-z0-9._]{1,30}", username):
            skipped.append({"username": username, "why": "bad username"}); continue
        if db.execute("SELECT 1 FROM prospects WHERE username=?", [username]).fetchone():
            skipped.append({"username": username, "why": "already in app"}); continue
        db.execute("""INSERT INTO prospects (username, full_name, bio, followers, following, posts_count,
                      profile_url, source_brands_str, score, recent_images) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                   [username, str(it.get("full_name") or "")[:100], str(it.get("bio") or "")[:500],
                    int(it.get("followers") or 0), int(it.get("following") or 0), int(it.get("posts_count") or 0),
                    "https://www.instagram.com/" + username + "/", source, float(it.get("score") or 0), "[]"])
        added.append(username)
    db.commit()
    return jsonify({"added": len(added), "skipped": skipped})


@app.route("/api/sync/plan-products", methods=["POST"])
@sync_auth
def api_sync_plan_products():
    """Pick products ahead of the address. items: [{username, products: [...], note}]"""
    db = get_db()
    out = []
    for it in (request.json or {}).get("items") or []:
        row = db.execute("SELECT id FROM prospects WHERE username=?", [str(it.get("username", "")).lstrip("@")]).fetchone()
        if not row:
            out.append({"username": it.get("username"), "result": "unknown creator"})
            continue
        r = shipping.plan(db, row["id"], it.get("products") or [], str(it.get("note") or ""))
        db.commit()
        out.append({"username": it.get("username"), "status": r.get("status"), "products": r.get("products")})
    return jsonify(out)


@app.route("/api/sync/fix-address", methods=["POST"])
@sync_auth
def api_sync_fix_address():
    """Correct address fields only (no status, products, or DMs). items: [{username, name, address1, ...}]"""
    db = get_db()
    out = []
    for it in (request.json or {}).get("items") or []:
        row = db.execute("SELECT id FROM prospects WHERE username=?", [str(it.get("username", "")).lstrip("@")]).fetchone()
        if not row:
            out.append({"username": it.get("username"), "error": "unknown creator"}); continue
        fields = {k: it[k] for k in shipping.EDITABLE if k in it and k != "tracking"}
        try:
            r = shipping.update(db, row["id"], fields)
            out.append({"username": it.get("username"), "status": r["status"], "city": r["city"], "country": r["country"]})
        except ValueError as e:
            out.append({"username": it.get("username"), "error": str(e)})
    return jsonify(out)


@app.route("/api/sync/shipment-status", methods=["POST"])
@sync_auth
def api_sync_shipment_status():
    """Set one box's status (e.g. delivered/posted) and optionally append a note. No DMs."""
    d = request.json or {}
    db = get_db()
    row = db.execute("SELECT id FROM prospects WHERE username=?", [str(d.get("username", "")).lstrip("@")]).fetchone()
    if not row:
        return jsonify({"error": "unknown creator"}), 404
    if d.get("status") not in shipping.STATUSES:
        return jsonify({"error": "bad status"}), 400
    fields = {"status": d["status"]}
    if d.get("note"):
        cur = db.execute("SELECT note FROM shipments WHERE prospect_id=?", [row["id"]]).fetchone()
        old = (cur["note"] if cur else "") or ""
        if d["note"] not in old:
            fields["note"] = (old + "\n" + d["note"]).strip()
    try:
        r = shipping.update(db, row["id"], fields)
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    return jsonify({"username": d.get("username"), "status": r["status"], "note": r.get("note")})


@app.route("/api/sync/queue-first-dm", methods=["POST"])
@sync_auth
def api_sync_queue_first_dm():
    """Queue Lance's first DM for one creator, for the Mac helper to send through Beeper.
    Refuses anyone @gravel has already messaged (Beeper chat, phone history, or app messages)
    and anyone whose past DMs haven't been checked yet."""
    return _queue_first_dm(str((request.json or {}).get("username", "")), 1, "auto")


@app.route("/api/outreach/send_stock", methods=["POST"])
@login_required
def api_outreach_send_stock():
    """One click: queue the stock first DM ("dude you're so rad...") to send through Beeper."""
    return _queue_first_dm(str((request.json or {}).get("username", "")), session.get("user_id") or 1, "stock")


def _queue_first_dm(username, user_id, source):
    db = get_db()
    u = username.strip().lstrip("@")
    row = db.execute("SELECT id FROM prospects WHERE username=?", [u]).fetchone()
    if not row:
        return jsonify({"error": "unknown creator"}), 404
    pid = row["id"]
    chat = db.execute("SELECT chat_id FROM beeper_chats WHERE prospect_id=?", [pid]).fetchone()
    hist = db.execute("SELECT found FROM history_checks WHERE prospect_id=?", [pid]).fetchone()
    msgs = db.execute("SELECT COUNT(*) FROM outreach_messages WHERE prospect_id=? AND status IN ('sent','queued')",
                      [pid]).fetchone()[0]
    if (chat and chat["chat_id"]) or msgs or (hist and hist["found"]):
        return jsonify({"error": "Already messaged by @gravel, so nothing was sent."}), 409
    if not hist:
        return jsonify({"error": "Not checked for past @gravel DMs yet (the Mac checks new creators overnight). Try tomorrow."}), 409
    text = oa.get_playbook(db)["scripts"]["first_dm"]
    db.execute("DELETE FROM outreach_messages WHERE prospect_id=? AND status='draft' AND stage='first_dm'", [pid])
    cur = db.execute("""INSERT INTO outreach_messages (prospect_id, stage, draft, final_text, status,
                  created_by, sent_by, source) VALUES (?, 'first_dm', ?, ?, 'queued', ?, ?, ?)""",
               [pid, text, text, user_id, user_id, source])
    db.commit()
    return jsonify({"ok": True, "queued": u, "id": cur.lastrowid, "text": text})


def shopify_hook_key():
    import hashlib
    return hashlib.sha256((os.environ.get("SYNC_SECRET", "") + ":shopify-hook").encode()).hexdigest()[:40]


@app.route("/api/sync/shopify/ready")
@sync_auth
def api_sync_shopify_ready():
    return jsonify({"shipments": shipping.ready_for_shopify(get_db()),
                    "hook_url": request.host_url.rstrip("/").replace("http://", "https://")
                                + "/api/shopify/fulfillment?key=" + shopify_hook_key()})


@app.route("/api/sync/shopify/order", methods=["POST"])
@sync_auth
def api_sync_shopify_order():
    d = request.json or {}
    try:
        shipping.set_shopify_order(get_db(), int(d["prospect_id"]), d["order_id"], d.get("order_name", ""))
    except (KeyError, ValueError) as e:
        return jsonify({"error": str(e)}), 400
    return jsonify({"ok": True})


@app.route("/api/sync/shopify/fulfillment", methods=["POST"])
@sync_auth
def api_sync_shopify_fulfillment():
    d = request.json or {}
    pid = shipping.apply_fulfillment(get_db(), d.get("order_id"), d.get("tracking", ""), d.get("tracking_url", ""),
                                     d.get("carrier", ""), d.get("shipment_status", ""))
    return jsonify({"prospect_id": pid})


@app.route("/api/shopify/fulfillment", methods=["POST"])
def api_shopify_fulfillment_hook():
    """Shopify webhook (fulfillments/create and fulfillments/update)."""
    if not len(os.environ.get("SYNC_SECRET", "")) >= 24 or \
            not hmac.compare_digest(shopify_hook_key(), request.args.get("key", "")):
        return jsonify({"error": "not found"}), 404
    f = request.get_json(silent=True) or {}
    nums = f.get("tracking_numbers") or ([f["tracking_number"]] if f.get("tracking_number") else [])
    urls = f.get("tracking_urls") or ([f["tracking_url"]] if f.get("tracking_url") else [])
    try:
        shipping.apply_fulfillment(get_db(), f.get("order_id"), ", ".join(n for n in nums if n),
                                   urls[0] if urls else "", f.get("tracking_company") or "",
                                   f.get("shipment_status") or "")
    except Exception as e:  # never make Shopify retry forever
        app.logger.warning("shopify hook: %s", e)
    return jsonify({"ok": True})


@app.route("/api/sync/shipping-digest")
@sync_auth
def api_sync_shipping_digest():
    return jsonify(shipping.digest(get_db(), request.args.get("since")))


@app.route("/api/sync/history", methods=["POST"])
@sync_auth
def api_sync_history():
    return jsonify(oa.import_history(get_db(), (request.json or {}).get("items") or []))


@app.route("/api/outreach/playbook", methods=["GET", "POST"])
@login_required
def api_outreach_playbook():
    db = get_db()
    if request.method == "POST":
        pb = oa.save_playbook(db, request.json or {})
    else:
        pb = oa.get_playbook(db)
    stages = [{"key": k, "label": v["label"]} for k, v in oa.STAGES.items() if k != "conversation"]
    users = [dict(u) for u in db.execute("SELECT id, name, email FROM users ORDER BY id").fetchall()]
    return jsonify({"playbook": pb, "stages": stages, "users": users,
                    "examples_learned": oa.count_learned(db)})


# ── HTML Templates ─────────────────────────────────────────────────────────────

INVITE_HTML = """<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>Join the team</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
     background:#f5f5f5;display:flex;align-items:center;justify-content:center;
     min-height:100vh;padding:24px}
.card{background:white;border-radius:16px;padding:40px;width:100%;max-width:400px;
      box-shadow:0 4px 24px rgba(0,0,0,.08)}
h1{font-size:22px;font-weight:700;margin-bottom:6px}
.sub{font-size:14px;color:#888;margin-bottom:28px}
.email-badge{background:#f0f4ff;color:#3355aa;font-size:13px;font-weight:600;
             padding:6px 12px;border-radius:6px;display:inline-block;margin-bottom:24px}
label{font-size:12px;font-weight:600;color:#555;text-transform:uppercase;
      letter-spacing:.4px;display:block;margin-bottom:4px}
input{width:100%;padding:11px 14px;border:1.5px solid #e0e0e0;border-radius:8px;
      font-size:15px;outline:none;margin-bottom:14px}
input:focus{border-color:#111}
.btn{width:100%;padding:12px;background:#111;color:white;border:none;
     border-radius:8px;font-size:15px;font-weight:600;cursor:pointer;margin-top:4px}
.btn:hover{background:#333}
.error{color:#dc2626;font-size:13px;margin-bottom:14px}
</style></head>
<body><div class="card">
  <h1>You're invited 🎉</h1>
  <p class="sub">Set up your account to get started.</p>
  <div class="email-badge">{{ email }}</div>
  {% if error %}<div class="error">{{ error }}</div>{% endif %}
  <form method="post">
    <label>Your name</label>
    <input name="name" type="text" placeholder="First Last" autocomplete="name">
    <label>Password</label>
    <input name="password" type="password" placeholder="At least 6 characters" autocomplete="new-password">
    <label>Confirm password</label>
    <input name="password2" type="password" placeholder="Repeat password" autocomplete="new-password">
    <button class="btn" type="submit">Create account &amp; sign in</button>
  </form>
</div></body></html>
"""

INVITE_INVALID_HTML = """<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>Invalid invite</title>
<style>
body{font-family:-apple-system,sans-serif;display:flex;align-items:center;
     justify-content:center;min-height:100vh;background:#f5f5f5}
.card{background:white;border-radius:16px;padding:40px;text-align:center;
      max-width:380px;box-shadow:0 4px 24px rgba(0,0,0,.08)}
h1{font-size:20px;margin-bottom:10px}
p{color:#888;font-size:14px;margin-bottom:20px}
a{color:#111;font-weight:600}
</style></head>
<body><div class="card">
  <h1>Invite not found</h1>
  <p>This invite link has already been used or is invalid.</p>
  <a href="/login">← Go to login</a>
</div></body></html>
"""

LOGIN_HTML = """<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>Product Seeding — Login</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
     background:#f5f5f5;display:flex;align-items:center;justify-content:center;min-height:100vh}
.card{background:white;border-radius:16px;padding:40px;width:360px;box-shadow:0 4px 24px rgba(0,0,0,.1)}
h1{font-size:22px;font-weight:700;margin-bottom:6px}
.sub{font-size:14px;color:#888;margin-bottom:28px}
label{font-size:13px;font-weight:600;color:#444;display:block;margin-bottom:4px}
input{width:100%;padding:10px 14px;border:1.5px solid #e0e0e0;border-radius:8px;
      font-size:14px;margin-bottom:16px;outline:none}
input:focus{border-color:#111}
button{width:100%;padding:12px;background:#111;color:white;border:none;
       border-radius:8px;font-size:15px;font-weight:600;cursor:pointer;margin-top:4px}
button:hover{background:#333}
.error{background:#fee;color:#c00;padding:10px 14px;border-radius:8px;
       font-size:13px;margin-bottom:16px}
.link{text-align:center;margin-top:16px;font-size:13px;color:#888}
.link a{color:#0066cc;text-decoration:none}
</style></head><body>
<div class="card">
  <img src="/static/logo.png" alt="Product Seeding" style="height:32px;width:auto;display:block;margin-bottom:20px">
  <p class="sub">Sign in to your account</p>
  {% if error %}<div class="error">{{ error }}</div>{% endif %}
  <form method="POST">
    <label>Email</label>
    <input type="email" name="email" placeholder="you@example.com" required autofocus>
    <label>Password</label>
    <input type="password" name="password" placeholder="••••••••" required>
    <button type="submit">Sign in</button>
  </form>
  <div class="link"><a href="/register">Create account</a></div>
</div>
</body></html>"""

REGISTER_HTML = """<!DOCTYPE html>
<html><head><meta charset="UTF-8"><title>Product Seeding — Create Account</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;
     background:#f5f5f5;display:flex;align-items:center;justify-content:center;min-height:100vh}
.card{background:white;border-radius:16px;padding:40px;width:360px;box-shadow:0 4px 24px rgba(0,0,0,.1)}
h1{font-size:22px;font-weight:700;margin-bottom:6px}
.sub{font-size:14px;color:#888;margin-bottom:28px}
label{font-size:13px;font-weight:600;color:#444;display:block;margin-bottom:4px}
input{width:100%;padding:10px 14px;border:1.5px solid #e0e0e0;border-radius:8px;
      font-size:14px;margin-bottom:16px;outline:none}
input:focus{border-color:#111}
button{width:100%;padding:12px;background:#111;color:white;border:none;
       border-radius:8px;font-size:15px;font-weight:600;cursor:pointer;margin-top:4px}
button:hover{background:#333}
.error{background:#fee;color:#c00;padding:10px 14px;border-radius:8px;
       font-size:13px;margin-bottom:16px}
.link{text-align:center;margin-top:16px;font-size:13px;color:#888}
.link a{color:#0066cc;text-decoration:none}
</style></head><body>
<div class="card">
  <img src="/static/logo.png" alt="Product Seeding" style="height:32px;width:auto;display:block;margin-bottom:20px">
  <p class="sub">{% if first_run %}Set up your workspace{% else %}Create your account{% endif %}</p>
  {% if error %}<div class="error">{{ error }}</div>{% endif %}
  <form method="POST">
    <label>Name</label>
    <input type="text" name="name" placeholder="Your name" required autofocus>
    <label>Email</label>
    <input type="email" name="email" placeholder="you@example.com" required>
    <label>Password</label>
    <input type="password" name="password" placeholder="••••••••" required>
    <label>Confirm Password</label>
    <input type="password" name="password2" placeholder="••••••••" required>
    <button type="submit">Create account</button>
  </form>
  <div class="link"><a href="/login">Back to sign in</a></div>
</div>
</body></html>"""

PACKING_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>Packing list · {{ today }}</title>
<style>
  body{font-family:-apple-system,Helvetica,Arial,sans-serif;margin:32px;color:#111}
  h1{font-size:20px;margin:0 0 4px} .sub{color:#777;font-size:13px;margin-bottom:24px}
  .row{border:1px solid #ddd;border-radius:8px;padding:14px 16px;margin-bottom:12px;page-break-inside:avoid;display:flex;gap:16px}
  .box{width:22px;height:22px;border:2px solid #111;border-radius:4px;flex:none;margin-top:2px}
  .who{font-weight:700} .addr{font-size:14px;line-height:1.45;margin:4px 0}
  .prods{font-size:14px} .prods li{margin:2px 0} .note{font-size:12px;color:#a15c00;margin-top:4px}
  @media print{body{margin:12px} .noprint{display:none}}
</style></head><body>
<button class="noprint" onclick="print()" style="float:right;padding:8px 14px">Print</button>
<h1>Gravel care packages</h1>
<div class="sub">{{ rows|length }} to pack · {{ today }}</div>
{% for r in rows %}
<div class="row"><div class="box"></div><div>
  <div class="who">@{{ r.username }}</div>
  <div class="addr">{{ r.name }}<br>{{ r.address1 }}{% if r.address2 %}<br>{{ r.address2 }}{% endif %}<br>
    {{ r.city }}{% if r.city %}, {% endif %}{{ r.state }} {{ r.zip }}{% if r.country != 'US' %}<br>{{ r.country }}{% endif %}</div>
  <ul class="prods">{% for p in r.products %}<li>{{ p }}</li>{% else %}<li><i>No products picked</i></li>{% endfor %}</ul>
  {% if r.note %}<div class="note">{{ r.note }}</div>{% endif %}
</div></div>
{% else %}<p>Nothing selected.</p>{% endfor %}
</body></html>"""


APP_HTML = """<!DOCTYPE html>
<html><head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Product Seeding</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#f5f5f5;min-height:100vh}

/* Header */
#header{position:fixed;top:0;left:0;right:0;height:56px;background:white;
        border-bottom:1px solid #e8e8e8;display:flex;align-items:center;
        padding:0 24px;gap:24px;z-index:200}
#header .logo{height:28px;width:auto;margin-right:8px;display:block}
.tab-btn{padding:6px 16px;border-radius:20px;border:none;background:none;
         font-size:14px;font-weight:500;cursor:pointer;color:#888}
.tab-btn.active{background:#111;color:white}
.spacer{flex:1}
.user-badge{font-size:13px;color:#888}
.logout-btn{font-size:13px;color:#0066cc;text-decoration:none;margin-left:16px}

/* ── DISCOVER TAB ─────────────────────────────────────────── */
#discover{display:none;flex-direction:column;align-items:center;
          justify-content:center;min-height:100vh;padding-top:56px}
#card-container{position:relative;width:380px;margin-top:24px}
.card{position:relative;width:100%;background:white;border-radius:16px;
      box-shadow:0 4px 20px rgba(0,0,0,.12);padding:24px;display:flex;
      flex-direction:column;cursor:grab;user-select:none;transition:transform .1s}
.card.dragging{cursor:grabbing;transition:none}
.card.fly-left{animation:flyLeft .3s ease forwards}
.card.fly-right{animation:flyRight .3s ease forwards}
@keyframes flyLeft{to{transform:translateX(-150%) rotate(-20deg);opacity:0}}
@keyframes flyRight{to{transform:translateX(150%) rotate(20deg);opacity:0}}
.card-score{position:absolute;top:16px;right:16px;background:#111;color:white;
            font-size:12px;font-weight:700;padding:4px 10px;border-radius:20px}
.card-avatar{width:52px;height:52px;border-radius:50%;
             background:linear-gradient(135deg,#667eea,#764ba2);
             display:flex;align-items:center;justify-content:center;
             font-size:20px;color:white;font-weight:700;margin-bottom:12px;flex-shrink:0}
.card-name{font-size:20px;font-weight:700;color:#111;margin-bottom:2px}
.card-handle a{font-size:13px;color:#0066cc;text-decoration:none}
.card-handle a:hover{text-decoration:underline}
.card-handle{margin-bottom:10px}
.card-stats{display:flex;gap:16px;margin-bottom:10px}
.stat-value{font-size:15px;font-weight:700;color:#111}
.stat-label{font-size:10px;color:#aaa;text-transform:uppercase;letter-spacing:.5px}
.card-bio{font-size:13px;color:#444;line-height:1.5;overflow:hidden;
          display:-webkit-box;-webkit-line-clamp:3;-webkit-box-orient:vertical;margin-bottom:8px}
.card-brands{display:flex;flex-wrap:wrap;gap:5px;margin-bottom:8px}
.follower-badge{display:inline-block;background:#e7f7ec;color:#1e7a3c;font-size:12px;font-weight:600;padding:4px 10px;border-radius:999px;margin:4px 0 6px}
.follower-badge-sm{color:#1e7a3c;font-weight:600}
.reach-btn{margin-top:12px;padding:9px 18px;border:2px solid #ddd;border-radius:20px;background:white;font-size:13px;font-weight:600;color:#444;cursor:pointer;transition:all .15s}
.reach-btn:hover{border-color:#111;color:#111}
.reach-toggle{display:inline-block;margin-top:4px;padding:2px 8px;border:1px solid #e0e0e0;border-radius:999px;background:white;font-size:11px;font-weight:600;color:#999;cursor:pointer;white-space:nowrap}
.reach-toggle:hover{border-color:#111;color:#111}
.reach-toggle.on{background:#111;border-color:#111;color:#fff}
.brand-tag{background:#f0f4ff;color:#3355aa;font-size:11px;padding:3px 8px;
           border-radius:20px;font-weight:500}
.image-grid{display:grid;grid-template-columns:repeat(3,1fr);gap:3px;
            border-radius:8px;overflow:hidden;margin-top:4px}
.image-grid img{width:100%;aspect-ratio:1;object-fit:cover;display:block}
.image-grid-placeholder{background:#f0f0f0;aspect-ratio:1;display:flex;
                         align-items:center;justify-content:center;color:#ccc;font-size:18px}
.overlay-label{position:absolute;top:24px;font-size:28px;font-weight:900;
               padding:5px 14px;border-radius:8px;border:4px solid;
               opacity:0;pointer-events:none;transition:opacity .1s}
.overlay-yes{left:20px;color:#22c55e;border-color:#22c55e;transform:rotate(-15deg)}
.overlay-no{right:20px;color:#ef4444;border-color:#ef4444;transform:rotate(15deg)}
#buttons{display:flex;gap:10px;margin-top:20px;align-items:center}
.btn{width:56px;height:56px;border-radius:50%;border:none;font-size:22px;cursor:pointer;
     background:white;box-shadow:0 2px 10px rgba(0,0,0,.15);transition:transform .1s,box-shadow .1s}
.btn:hover{transform:scale(1.1);box-shadow:0 4px 16px rgba(0,0,0,.2)}
.btn-divider{width:1px;height:36px;background:#e0e0e0;margin:0 6px}
#rating-bar{display:none}
.rating-btn{width:42px;height:42px;border-radius:50%;border:2px solid #ddd;background:white;
            font-size:15px;font-weight:700;cursor:pointer;color:#888;transition:all .15s}
.rating-btn:hover{border-color:#111;color:#111;transform:scale(1.1)}
#counter{font-size:13px;color:#888;margin-top:10px}
#hint{margin-top:8px;font-size:11px;color:#bbb}
#done-screen{text-align:center;display:none}
#done-screen h2{font-size:26px;margin-bottom:8px}
#done-screen p{color:#888;font-size:14px}
#start-screen{display:flex;align-items:center;justify-content:center;padding-top:56px;min-height:100vh}
#start-card{background:white;border-radius:20px;box-shadow:0 4px 24px rgba(0,0,0,.1);
            padding:48px 40px;text-align:center;width:340px}
#start-icon{font-size:48px;margin-bottom:16px}
#start-card h2{font-size:22px;font-weight:700;margin-bottom:8px}
#start-sub{font-size:14px;color:#888;margin-bottom:28px}
#start-btn{padding:14px 32px;background:#111;color:white;border:none;border-radius:10px;
           font-size:16px;font-weight:600;cursor:pointer;transition:background .15s;width:100%}
#start-btn:hover:not(:disabled){background:#333}
#start-btn:disabled{background:#ccc;cursor:default}

/* ── REVIEWED TAB ─────────────────────────────────────────── */
#reviewed{display:none;padding:80px 24px 40px}
.reviewed-header{display:flex;justify-content:space-between;align-items:center;margin-bottom:20px}
.reviewed-header h2{font-size:20px;font-weight:700}
.add-link{display:flex;align-items:center;gap:8px;margin:-8px 0 18px;flex-wrap:wrap}
.add-link input{flex:1;min-width:260px;max-width:460px;padding:9px 12px;border:1px solid #ddd;border-radius:8px;font-size:14px}
.add-link button{padding:9px 14px;border-radius:8px;border:1px solid #111;background:#111;color:#fff;font-size:14px;cursor:pointer}
.add-link .rate-pick{display:none;align-items:center;gap:6px;font-size:14px;color:#333}
.add-link .rate-pick button{background:#fff;color:#111;border:1px solid #ccc;min-width:38px}
.add-link .rate-pick button:hover{background:#111;color:#fff}
.add-link-msg{font-size:13px;color:#555}
.avg-rating-cell .avg-tooltip{
  display:none;position:absolute;bottom:calc(100% + 6px);left:50%;transform:translateX(-50%);
  background:#222;border-radius:8px;padding:8px 12px;white-space:nowrap;
  font-size:12px;line-height:1.8;z-index:100;
  box-shadow:0 4px 12px rgba(0,0,0,.3);pointer-events:none}
.avg-rating-cell:hover .avg-tooltip{display:block}
.reviewed-meta{font-size:13px;color:#888}
.table-wrap{background:white;border-radius:12px;box-shadow:0 2px 12px rgba(0,0,0,.07);overflow:hidden}
table{width:100%;border-collapse:collapse;font-size:13px}
th{padding:10px 14px;text-align:left;font-size:11px;color:#888;text-transform:uppercase;
   letter-spacing:.5px;border-bottom:1px solid #f0f0f0;background:#fafafa;cursor:pointer;
   user-select:none;white-space:nowrap}
th:hover{color:#111}
td{padding:10px 14px;border-bottom:1px solid #f8f8f8;vertical-align:middle}
tr:last-child td{border-bottom:none}
tr:hover td{background:#fafafa}
.t-name{font-weight:600;color:#111}
.t-handle{color:#0066cc;text-decoration:none;font-size:12px}
.t-handle:hover{text-decoration:underline}
.t-followers{font-weight:600}
.rating-stars{display:flex;gap:2px}
.star{font-size:14px;cursor:pointer;color:#ddd}
.star.on{color:#f59e0b}
.t-status select,.t-notes input{border:1px solid #e8e8e8;border-radius:6px;
  padding:4px 8px;font-size:12px;background:white;color:#444;width:100%}
.t-status select:focus,.t-notes input:focus{outline:none;border-color:#aaa}
.t-badge{display:inline-block;padding:2px 8px;border-radius:20px;font-size:11px;font-weight:500}
.badge-yes{background:#dcfce7;color:#16a34a}
.badge-no{background:#fee2e2;color:#dc2626}
.badge-sent{background:#dbeafe;color:#2563eb}
.badge-empty{background:#f3f4f6;color:#9ca3af}
.filter-bar{display:flex;gap:12px;margin-bottom:16px;flex-wrap:wrap;align-items:center}
.filter-bar input{padding:8px 14px;border:1.5px solid #e8e8e8;border-radius:8px;
                   font-size:13px;width:240px;outline:none}
.filter-bar input:focus{border-color:#111}
.filter-btn{padding:7px 14px;border-radius:20px;border:1.5px solid #e0e0e0;
            background:white;font-size:12px;cursor:pointer;color:#555}
.filter-btn.active{background:#111;color:white;border-color:#111}

.analysis-filter-btn{padding:6px 14px;border:1.5px solid #e0e0e0;border-radius:20px;background:white;font-size:12px;font-weight:600;color:#888;cursor:pointer;transition:all .15s}
.analysis-filter-btn.active{background:#111;color:white;border-color:#111}
.post-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px;margin-top:12px;margin-bottom:28px}
.post-card{border-radius:10px;overflow:hidden;background:#f5f5f5;text-decoration:none;display:block}
.post-card img{width:100%;aspect-ratio:1;object-fit:cover;display:block}
.post-meta{padding:6px 8px;font-size:11px;color:#555;display:flex;gap:8px}
.account-section{margin-bottom:32px;padding-bottom:24px;border-bottom:1px solid #f0f0f0}
.account-section:last-child{border-bottom:none}

/* ── SETTINGS TAB ─────────────────────────────────────────── */
.settings-section{background:white;border-radius:12px;padding:24px;margin-bottom:16px;
                  box-shadow:0 2px 8px rgba(0,0,0,.06)}
.settings-label{font-size:15px;font-weight:600;color:#111;margin-bottom:4px}
.settings-desc{font-size:13px;color:#888;margin-bottom:14px}
.settings-field{display:flex;flex-direction:column;gap:4px}
.settings-field label{font-size:12px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:.4px}
.settings-field input{width:160px;padding:9px 12px;border:1.5px solid #e0e0e0;border-radius:8px;
                       font-size:14px;outline:none}
.settings-field input:focus{border-color:#111}
#brand-input{flex:1;padding:9px 12px;border:1.5px solid #e0e0e0;border-radius:8px;font-size:14px;outline:none}
#brand-input:focus{border-color:#111}
.add-btn{padding:9px 18px;background:#111;color:white;border:none;border-radius:8px;
         font-size:14px;font-weight:600;cursor:pointer}
.add-btn:hover{background:#333}
#brand-chips{display:flex;flex-wrap:wrap;gap:8px;margin-top:4px}
.brand-chip{display:flex;align-items:center;gap:6px;background:#f0f4ff;color:#3355aa;
            font-size:13px;font-weight:500;padding:5px 10px;border-radius:20px}
.brand-chip button{background:none;border:none;color:#99aacc;cursor:pointer;
                   font-size:14px;padding:0;line-height:1}
.brand-chip button:hover{color:#e00}

/* ── OUTREACH TAB ─────────────────────────────────────────── */
#outreach{display:none;padding:80px 24px 40px;max-width:820px;margin:0 auto}
.o-head{display:flex;justify-content:space-between;align-items:flex-end;margin-bottom:18px;gap:16px}
.o-head h2{font-size:20px;font-weight:700;margin-bottom:4px}
.o-sub{font-size:13px;color:#888}
.o-btn{padding:8px 14px;border-radius:8px;border:1.5px solid #e0e0e0;background:white;
       font-size:13px;font-weight:600;color:#444;cursor:pointer;white-space:nowrap}
.o-btn:hover{border-color:#111;color:#111}
.o-btn.primary{background:#111;color:white;border-color:#111}
.o-btn.primary:hover{background:#333}
.o-btn:disabled{opacity:.5;cursor:default}
.o-banner{background:#fff7e6;border:1px solid #ffd591;color:#8a5a00;border-radius:10px;
          padding:12px 16px;font-size:13px;margin-bottom:16px}
.o-card{background:white;border-radius:12px;box-shadow:0 2px 10px rgba(0,0,0,.06);
        padding:18px 20px;margin-bottom:14px}
.o-card-top{display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap}
.o-name{font-weight:700;color:#111;font-size:15px}
.pipe-stages{display:flex;flex-wrap:wrap;gap:8px}
.pipe-st{border:1.5px solid #e8e8e8;background:#fff;border-radius:12px;padding:10px 12px;min-width:118px;text-align:left;cursor:pointer;font-family:inherit}
.pipe-st b{display:block;font-size:20px}
.pipe-st span{font-size:12px;color:#666}
.pipe-st.on{border-color:#111;background:#111}.pipe-st.on b,.pipe-st.on span{color:#fff}
.pipe-st.zero{opacity:.45}
.pipe-row{display:grid;grid-template-columns:minmax(180px,1.4fr) 70px 90px minmax(150px,1fr) minmax(140px,1.4fr) 90px;gap:10px;align-items:center;padding:9px 14px;border-bottom:1px solid #f0f0f0;font-size:13px}
.pipe-row:last-child{border-bottom:none}
.pipe-needs{display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:10px;margin-bottom:16px}
.pipe-need{background:#fff7ed;border:1.5px solid #fed7aa;border-radius:12px;padding:12px 14px;font-size:13px}
.pipe-need b{font-size:14px}
.pipe-need .o-btn{margin-top:8px}
.stage-tag{display:inline-block;font-size:11px;font-weight:600;padding:3px 9px;border-radius:20px;white-space:nowrap}
.stage-not_contacted,.stage-done,.stage-not_interested{background:#f1f1f1;color:#666}
.stage-dmd{background:#eef2ff;color:#3346a8}
.stage-talking{background:#e0f2fe;color:#075985}
.stage-needs_picks,.stage-ready{background:#ffedd5;color:#9a3412}
.stage-shipped,.stage-delivered{background:#dcfce7;color:#166534}
.stage-posted,.stage-partner{background:#fef9c3;color:#854d0e}
.stage-on_hold{background:#fde2e2;color:#9b1c1c}
.ship-rate{display:inline-block;margin:3px 0 2px;font-size:12px;font-weight:700;padding:2px 9px;border-radius:20px;background:#fef3c7;color:#92400e}
.o-stage{font-size:11px;font-weight:600;padding:3px 9px;border-radius:20px;background:#eef2ff;color:#3346a8}
.o-meta{font-size:12px;color:#999}
.o-card textarea{width:100%;min-height:84px;border:1.5px solid #e8e8e8;border-radius:8px;
                 padding:10px 12px;font-size:14px;line-height:1.5;font-family:inherit;resize:vertical;outline:none}
.o-card textarea:focus{border-color:#111}
.o-actions{display:flex;gap:8px;margin-top:10px;flex-wrap:wrap;align-items:center}
.o-guidance{flex:1;min-width:180px;padding:8px 10px;border:1.5px solid #e8e8e8;border-radius:8px;font-size:12px;outline:none}
.o-history{font-size:12px;color:#777;margin-bottom:10px;border-left:3px solid #f0f0f0;padding-left:10px}
.o-history div{margin-bottom:3px}
.o-err{color:#dc2626;font-size:12px;margin-top:6px}
.o-reply{background:#ecfdf5;border:1px solid #a7f3d0;color:#065f46;border-radius:8px;padding:8px 10px;font-size:13px;margin:6px 0 10px}
.o-drafting{color:#999;font-size:13px;padding:14px 0}
#o-playbook{display:none;background:white;border-radius:12px;box-shadow:0 2px 10px rgba(0,0,0,.06);padding:22px;margin-bottom:20px}
#o-playbook label{display:block;font-size:12px;font-weight:600;color:#555;text-transform:uppercase;letter-spacing:.4px;margin:14px 0 5px}
#o-playbook textarea,#o-playbook input{width:100%;border:1.5px solid #e0e0e0;border-radius:8px;padding:9px 11px;font-size:13px;font-family:inherit;outline:none}
#o-playbook textarea{min-height:64px;resize:vertical}
#o-playbook .o-nums{display:flex;gap:14px}
#o-playbook .o-nums > div{flex:1}
.o-section-title{font-size:13px;font-weight:700;color:#555;margin:26px 0 10px;text-transform:uppercase;letter-spacing:.4px}
.o-wait-row{display:flex;justify-content:space-between;font-size:13px;padding:8px 0;border-bottom:1px solid #f3f3f3;color:#555}
.dm-done{font-size:12px;font-weight:700;color:#16a34a;white-space:nowrap}.dm-sub{font-size:11px;color:#888;white-space:nowrap}
.found-via{font-size:11px;color:#999;margin-top:2px}.found-via a{color:#888;text-decoration:none;border-bottom:1px dotted #ccc}.found-via a:hover{color:#111}

  .ship-badge{background:#e11d48;color:#fff;border-radius:99px;font-size:11px;padding:1px 7px;margin-left:4px;vertical-align:1px}
  .ship-group{margin-bottom:28px}
  .ship-gh{display:flex;justify-content:space-between;align-items:flex-end;gap:12px;margin-bottom:10px}
  .ship-card{display:grid;grid-template-columns:minmax(0,1.1fr) minmax(0,1fr) minmax(0,1.2fr);gap:18px;background:#fff;border:1px solid #ececec;border-radius:12px;padding:16px;margin-bottom:10px}
  .ship-who{display:flex;gap:10px;align-items:flex-start} .ship-who img{width:52px;height:52px;border-radius:8px;object-fit:cover;flex:none}
  .ship-who a{color:#111;text-decoration:none}
  .ship-addr{font-size:13.5px;line-height:1.45}
  .ship-note{background:#fff7e6;color:#8a5300;border-radius:6px;padding:6px 8px;font-size:12px;margin:8px 0}
  .ship-raw{white-space:pre-wrap;font-size:12px;color:#555;background:#fafafa;border-radius:6px;padding:6px 8px;margin-top:4px}
  .ship-chk{display:flex;gap:8px;align-items:center;font-size:13.5px;margin:3px 0;cursor:pointer}
  .ship-pg label{display:flex;gap:8px;align-items:center;cursor:pointer}
  .ship-color{font-size:12.5px;padding:2px 4px;border-radius:6px;border:1px solid #ccc;background:#fff}
  .ship-chk input{width:auto}
  .ship-pill{display:inline-block;background:#f1f1f1;border-radius:99px;padding:2px 8px;font-size:12px;margin:2px}
  .ship-act{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px}
  .ship-in{border:1.5px solid #e8e8e8;border-radius:8px;padding:7px 10px;font-size:13px;font-family:inherit;width:100%;margin:3px 0;outline:none}
  .ship-act .ship-in{width:180px;margin:0}
  .ship-lbl{display:block;font-size:12px;font-weight:600;color:#666;margin:10px 0 4px}
  .ship-ta{width:100%;min-height:60px;border:1.5px solid #e8e8e8;border-radius:8px;padding:8px 10px;font-size:13.5px;font-family:inherit;outline:none;resize:vertical}
  @media (max-width:760px){.ship-card{grid-template-columns:1fr}}
  .ship-stage{border:1.5px solid #e8e8e8;border-radius:8px;padding:5px 8px;font-size:13px;background:#fff;width:auto}
  .ship-star.on{background:#fef3c7;border-color:#f59e0b}
  details.ship-group > summary{list-style:none}
  details.ship-group > summary::-webkit-details-marker{display:none}
</style>
</head><body>

<div id="header">
  <img src="/static/logo.png" class="logo" alt="Product Seeding">
  <button class="tab-btn {% if tab=='pipeline' %}active{% endif %}" onclick="showTab('pipeline')">Pipeline <span id="pipe-badge" class="ship-badge" style="display:none"></span></button>
  <button class="tab-btn {% if tab=='discover' %}active{% endif %}" onclick="showTab('discover')">Discover</button>
  <button class="tab-btn {% if tab=='reviewed' %}active{% endif %}" onclick="showTab('reviewed')">Reviewed</button>
  <button class="tab-btn {% if tab=='shipping' %}active{% endif %}" onclick="showTab('shipping')">Addresses <span id="ship-badge" class="ship-badge" style="display:none"></span></button>
  <button class="tab-btn {% if tab=='partners' %}active{% endif %}" onclick="showTab('partners')">Partners</button>
  <button class="tab-btn {% if tab=='settings' %}active{% endif %}" onclick="showTab('settings')">Settings</button>
  <button class="tab-btn {% if tab=='analysis' %}active{% endif %}" onclick="showTab('analysis')">Analysis</button>
  <div class="spacer"></div>
  <span class="user-badge">{{ user.name or user.email }}</span>
  <a class="logout-btn" href="/logout">Sign out</a>
</div>

<!-- ── DISCOVER ───────────────────────────────────────────── -->
<div id="discover">
  <div id="start-screen">
    <div id="start-card">
      <div id="start-icon">👋</div>
      <h2>Ready to review?</h2>
      <p id="start-sub">Loading prospects…</p>
      <button id="start-btn" onclick="startReviewing()" disabled>Start Reviewing</button>
    </div>
  </div>
  <div id="card-container" style="display:none"></div>
  <div id="buttons" style="display:none">
    <button onclick="excludeAccount()" title="Brand, event, or not relevant — hide forever"
      style="padding:8px 14px;border:2px solid #e0e0e0;border-radius:20px;
             background:white;font-size:12px;font-weight:600;color:#888;cursor:pointer;
             transition:all .15s" onmouseover="this.style.borderColor='#111';this.style.color='#111'"
             onmouseout="this.style.borderColor='#e0e0e0';this.style.color='#888'">
      🏢 Brand
    </button>
    <button class="btn btn-no" onclick="swipe('left')" title="Pass (0)">❌</button>
    <div class="btn-divider"></div>
    <button class="rating-btn" onclick="rate(1)">1</button>
    <button class="rating-btn" onclick="rate(2)">2</button>
    <button class="rating-btn" onclick="rate(3)">3</button>
    <button class="rating-btn" onclick="rate(4)">4</button>
    <button class="rating-btn" onclick="rate(5)">5</button>
  </div>
  <button id="reach-btn" class="reach-btn" style="display:none" onclick="rate(2, true)"
    title="Saves a 2, and they still get the DM and a box">📣 Not a great fit, big following: send anyway</button>
  <div id="rating-bar" style="display:none"></div>
  <div id="counter" style="display:none"></div>
  <div id="hint" style="display:none">← / → to swipe &nbsp;•&nbsp; 1–5 to rate &nbsp;•&nbsp; B for big following &nbsp;•&nbsp; ↑ or click @handle to open profile</div>
  <div id="popup-blocked-msg" style="display:none;margin-top:10px;padding:8px 14px;background:#fff3cd;border:1px solid #ffc107;border-radius:8px;font-size:12px;color:#856404;max-width:380px;text-align:center">
    ⚠️ Popups are blocked. Click the address bar icon to <strong>allow popups for localhost:5001</strong>, then click any @handle to reopen.
  </div>
  <div id="ig-debug" style="margin-top:8px;font-size:11px;color:#aaa"></div>
  <div id="done-screen">
    <h2>🎉 All done!</h2>
    <p>You've reviewed all prospects.</p>
  </div>
</div>

<!-- ── REVIEWED ───────────────────────────────────────────── -->
<div id="reviewed">
  <div class="reviewed-header">
    <h2>Reviewed Profiles</h2>
    <span class="reviewed-meta" id="reviewed-count"></span>
  </div>
  <div class="add-link">
    <input type="text" id="add-link-url" placeholder="Paste an Instagram link or @handle to add someone"
           onkeydown="if(event.key==='Enter')askLinkRating()">
    <button id="add-link-btn" onclick="askLinkRating()">Add</button>
    <span class="rate-pick" id="add-link-rate">What rating?
      <button onclick="submitLink(1)">1</button><button onclick="submitLink(2)">2</button><button onclick="submitLink(3)">3</button><button onclick="submitLink(4)">4</button><button onclick="submitLink(5)">5</button>
      <button onclick="submitLink(2, true)" title="Saves a 2, and they still get the DM and a box">📣 Big following, send anyway</button>
      <button onclick="cancelLink()" style="border:none;color:#888">Cancel</button></span>
    <span class="add-link-msg" id="add-link-msg"></span>
  </div>
  <div class="filter-bar">
    <input type="text" id="search" placeholder="Search name or handle…" oninput="renderTable()">
    <button class="filter-btn active" data-min="1" data-max="5" onclick="setFilter(this)">All rated</button>
    <button class="filter-btn" data-min="4" data-max="5" onclick="setFilter(this)">★★★★+</button>
    <button class="filter-btn" data-min="3" data-max="5" onclick="setFilter(this)">★★★+</button>
    <button class="filter-btn" data-min="1" data-max="2" onclick="setFilter(this)">Low</button>
    <button class="filter-btn" data-min="1" data-max="5" data-reach="1" onclick="setFilter(this)">📣 Big following</button>
    <label style="display:flex;align-items:center;gap:6px;font-size:13px;color:#555;margin-left:8px;white-space:nowrap">
      <input type="checkbox" id="hide-messaged" style="width:auto" onchange="renderTable()"> Hide already messaged</label>
  </div>
  <div class="table-wrap">
    <table>
      <thead>
        <tr>
          <th onclick="sortBy('full_name')">Name</th>
          <th onclick="sortBy('followers')">Followers</th>
          <th onclick="sortBy('rating')">Rating</th>
          <th>Status</th>
          <th>Notes</th>
          <th onclick="sortBy('score')">Score</th>
        </tr>
      </thead>
      <tbody id="reviewed-tbody"></tbody>
    </table>
  </div>
</div>

<!-- ── OUTREACH ───────────────────────────────────────────── -->
<div id="outreach" style="display:none">
  <div class="o-head">
    <div>
      <h2>Outreach</h2>
      <div class="o-sub" id="o-sub">Creators the team rated highly. The agent drafts each next message; you send it.</div>
    </div>
    <div style="display:flex;gap:8px">
      <button class="o-btn" onclick="togglePlaybook()">✍️ Playbook</button>
      <button class="o-btn" onclick="loadOutreach()">↻ Refresh</button>
    </div>
  </div>
  <div id="o-beeper" class="o-meta" style="margin:-8px 0 14px"></div>
  <div id="o-banner" class="o-banner" style="display:none"></div>
  <div id="o-playbook">
    <div style="font-size:15px;font-weight:700;margin-bottom:2px">Playbook</div>
    <div class="o-sub" id="o-learned">Your scripts and voice. The agent follows these, and learns from every message you actually send.</div>
    <label>What we're sending &amp; why</label>
    <textarea id="pb-about" style="min-height:90px"></textarea>
    <label>Voice &amp; rules</label>
    <textarea id="pb-voice"></textarea>
    <label>Sign-off / who it's from</label>
    <input id="pb-sign_off" type="text">
    <div id="pb-scripts"></div>
    <div class="o-nums">
      <div><label>Min team rating</label><input id="pb-min_rating" type="number" min="1" max="5"></div>
      <div><label>Days before follow-up</label><input id="pb-nudge_days" type="number" min="1" max="60"></div>
      <div><label>Max follow-ups</label><input id="pb-max_followups" type="number" min="0" max="5"></div>
    </div>
    <label>Learn my voice from</label>
    <div class="o-sub" style="margin-bottom:6px">Only messages these people send through this app (Mark sent or Send via Beeper) teach the agent. DMs typed straight into Instagram never do.</div>
    <div id="pb-learn" style="display:flex;gap:14px;flex-wrap:wrap"></div>
    <label style="display:flex;align-items:center;gap:8px;text-transform:none;letter-spacing:0;font-size:13px;color:#444;margin-top:16px">
      <input id="pb-auto_draft" type="checkbox" style="width:auto"> Agent drafts automatically (top 10, and after each high rating). Off = you write, it learns.
    </label>
    <div class="o-actions" style="margin-top:16px">
      <button class="o-btn primary" onclick="savePlaybook()">Save playbook</button>
      <span id="pb-msg" class="o-meta"></span>
    </div>
  </div>
  <div id="o-firstdm" class="o-card">
    <div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px">
      <div style="font-size:15px;font-weight:700">Your first DM</div>
      <span id="fd-msg" class="o-meta"></span>
    </div>
    <div class="o-sub" style="margin:2px 0 10px">Write the first message the way you'd send it. <b>{first name}</b> fills in automatically; put anything personal in [brackets] and you'll fill it per creator. "Write it myself" starts from this, and the agent uses it as the backbone of its drafts.</div>
    <textarea id="fd-text" style="width:100%;min-height:96px;border:1.5px solid #e8e8e8;border-radius:8px;padding:10px 12px;font-size:14px;line-height:1.5;font-family:inherit;resize:vertical;outline:none" oninput="document.getElementById('fd-msg').textContent='Unsaved changes'"></textarea>
    <div class="o-actions"><button class="o-btn primary" onclick="saveFirstDm()">Save first DM</button></div>
  </div>
  <div id="o-ready"></div>
  <div id="o-waiting"></div>
</div>

<!-- ── SHIPPING ──────────────────────────────────────────── -->
<div id="pipeline" style="display:none;padding:80px 24px 40px;max-width:1060px;margin:0 auto">
  <div class="o-head">
    <div>
      <h2>Pipeline</h2>
      <div class="o-sub">Where every rated creator is right now. Worked out from the DMs and shipments, so it's always up to date and nobody sets it by hand.</div>
    </div>
    <div style="display:flex;gap:8px"><button class="o-btn" onclick="loadPipeline()">↻ Refresh</button></div>
  </div>
  <div id="pipe-needs"></div>
  <div id="pipe-stages" class="pipe-stages"></div>
  <div style="display:flex;gap:8px;align-items:center;margin:14px 0 10px">
    <input id="pipe-q" class="ship-in" placeholder="Find someone by handle or name" oninput="renderPipeList()" style="max-width:320px;margin:0">
    <span id="pipe-title" class="o-meta"></span>
  </div>
  <div id="pipe-list" class="o-card" style="padding:0"></div>
</div>

<div id="shipping" style="display:none;padding:80px 24px 40px;max-width:980px;margin:0 auto">
  <div class="o-head">
    <div>
      <h2>Addresses</h2>
      <div class="o-sub">Everyone who sent an address lands here automatically. Pick what they get, pack and ship, and move them along with the stage dropdown. Star the ones you click with to make them Trusted Partners.</div>
    </div>
    <div style="display:flex;gap:8px">
      <button class="o-btn" onclick="toggleShipSettings()">⚙️ Products &amp; messages</button>
      <button class="o-btn" onclick="loadShipping()">↻ Refresh</button>
    </div>
  </div>
  <div id="ship-settings" class="o-card" style="display:none">
    <label class="ship-lbl">Products you can send (one per line)</label>
    <textarea id="ship-products" class="ship-ta" style="min-height:90px"></textarea>
    <label class="ship-lbl">Thank-you DM, sent automatically when a US address comes in</label>
    <textarea id="ship-thanks" class="ship-ta"></textarea>
    <label style="display:flex;gap:8px;align-items:center;font-size:13px;color:#444;margin:6px 0 10px">
      <input type="checkbox" id="ship-auto_thanks" style="width:auto"> Send it automatically</label>
    <label class="ship-lbl">Tracking DM, sent automatically when Shopify gets a tracking number ({tracking} becomes the tracking link)</label>
    <textarea id="ship-tracking_msg" class="ship-ta"></textarea>
    <label class="ship-lbl">Check-in DM, sent <span id="ship-days"></span> days after you mark a package shipped</label>
    <textarea id="ship-checkin" class="ship-ta"></textarea>
    <div class="o-actions"><button class="o-btn primary" onclick="saveShipSettings()">Save</button><span id="ship-set-msg" class="o-meta"></span></div>
  </div>
  <div id="ship-summary" class="o-meta" style="margin:0 0 14px"></div>
  <div id="ship-list"></div>
</div>

<!-- ── TRUSTED PARTNERS ──────────────────────────────────── -->
<div id="partners" style="display:none;padding:80px 24px 40px;max-width:980px;margin:0 auto">
  <div class="o-head">
    <div>
      <h2>Trusted Partners</h2>
      <div class="o-sub">The creators you're actually homies with. When there's a new product to push, pick it here and send it to all of them in one go. Their address is already on file.</div>
    </div>
    <div style="display:flex;gap:8px"><button class="o-btn" onclick="loadPartners()">↻ Refresh</button></div>
  </div>
  <div id="pt-drop" class="o-card" style="display:none">
    <b>Send a drop</b>
    <div class="o-sub" style="margin:2px 0 10px">Tick the products, then send. Everyone selected below goes back to <b>Ready to pack</b> on the Addresses tab with these products, and their last package is saved to their history. No DM is sent.</div>
    <div id="pt-prods"></div>
    <input id="pt-extra" class="ship-in" placeholder="Something not on the list? Type it here" style="max-width:360px">
    <div class="o-actions"><button class="o-btn primary" onclick="sendDrop()">Send to selected partners</button>
      <span id="pt-msg" class="o-meta"></span></div>
  </div>
  <div id="pt-bar" class="o-meta" style="margin:0 0 12px"></div>
  <div id="pt-list"></div>
</div>

<!-- ── SETTINGS ──────────────────────────────────────────── -->
<div id="settings" style="display:none;padding:80px 24px 40px;max-width:680px;margin:0 auto">
  <h2 style="font-size:20px;font-weight:700;margin-bottom:6px">Settings</h2>
  <p style="font-size:14px;color:#888;margin-bottom:32px">Changes save automatically and apply to the next scrape.</p>

  <div class="settings-section">
    <div class="settings-label">Auto DM</div>
    <div class="settings-desc">Sends your first DM by itself through Beeper to every creator rated at or above the minimum. It only goes to people the Mac has checked for old @gravel DMs and found none, never to anyone already messaged, and at most 40 a day.</div>
    <label style="display:flex;align-items:center;gap:8px;font-size:14px;margin:8px 0 12px">
      <input id="ad-on" type="checkbox" style="width:auto"> Auto-send the first DM
    </label>
    <label style="font-size:13px;color:#555">Minimum team rating <input id="ad-min" type="number" min="1" max="5" style="width:70px;margin-left:6px"></label>
    <textarea id="ad-text" style="width:100%;min-height:90px;margin-top:12px;border:1.5px solid #e8e8e8;border-radius:8px;padding:10px 12px;font-size:14px;line-height:1.5;font-family:inherit;resize:vertical"></textarea>
    <div style="display:flex;gap:10px;align-items:center;margin-top:10px">
      <button class="o-btn primary" onclick="saveAutoDm()">Save</button><span id="ad-msg" class="o-meta"></span>
    </div>
  </div>

  <div class="settings-section">
    <div class="settings-label">Brands to scrape</div>
    <div class="settings-desc">Instagram handles to pull tagged posts from. One brand per entry.</div>
    <div id="brand-chips"></div>
    <div style="display:flex;gap:8px;margin-top:10px">
      <input id="brand-input" type="text" placeholder="e.g. arcteryx" onkeydown="if(event.key==='Enter')addBrand()">
      <button class="add-btn" onclick="addBrand()">Add</button>
    </div>
  </div>

  <div class="settings-section">
    <div class="settings-label">Follower range</div>
    <div class="settings-desc">Only include accounts within this follower range.</div>
    <div style="display:flex;gap:16px;align-items:center;flex-wrap:wrap">
      <div class="settings-field">
        <label>Min followers</label>
        <input type="number" id="min_followers" min="0" step="100" onchange="saveConfig()">
      </div>
      <div style="color:#ccc;font-size:20px;padding-top:18px">—</div>
      <div class="settings-field">
        <label>Max followers</label>
        <input type="number" id="max_followers" min="0" step="1000" onchange="saveConfig()">
      </div>
    </div>
  </div>

  <div class="settings-section">
    <div class="settings-label">Scrape depth</div>
    <div class="settings-desc">How many tagged posts to pull per brand. More = broader results but slower scrape.</div>
    <div class="settings-field">
      <label>Posts per brand</label>
      <input type="number" id="posts_per_brand" min="50" max="5000" step="50" onchange="saveConfig()">
    </div>
  </div>

  <div class="settings-section">
    <div class="settings-label">Engagement filter</div>
    <div class="settings-desc">Minimum engagement rate (likes+comments / followers). 0.02 = 2%.</div>
    <div class="settings-field">
      <label>Min engagement rate</label>
      <input type="number" id="min_engagement_rate" min="0" max="1" step="0.01" onchange="saveConfig()">
    </div>
  </div>

  <div class="settings-section">
    <div class="settings-label">Outreach statuses</div>
    <div class="settings-desc">The options that appear in the Status dropdown on the Reviewed tab.</div>
    <div id="status-chips"></div>
    <div style="display:flex;gap:8px;margin-top:10px">
      <input id="status-input" type="text" placeholder="e.g. shipped" onkeydown="if(event.key==='Enter')addStatus()">
      <button class="add-btn" onclick="addStatus()">Add</button>
    </div>
  </div>

  <div class="settings-section">
    <div class="settings-label">Team</div>
    <div class="settings-desc">People who can log in and review prospects.</div>
    <div id="team-list" style="margin-bottom:16px"></div>
    <div style="border-top:1px solid #f0f0f0;padding-top:16px">
      <div style="font-size:13px;font-weight:600;color:#444;margin-bottom:12px">Invite a teammate</div>
      <div style="display:flex;flex-direction:column;gap:10px;max-width:360px">
        <input id="new-email" type="email" placeholder="their@email.com"
               style="padding:9px 12px;border:1.5px solid #e0e0e0;border-radius:8px;font-size:14px;outline:none">
        <div style="display:flex;align-items:center;gap:12px">
          <button class="add-btn" onclick="inviteTeammate()">Send invite</button>
          <span id="team-msg" style="font-size:13px;color:#888"></span>
        </div>
        <div id="invite-link-box" style="display:none;background:#f0f4ff;border-radius:8px;padding:12px">
          <div style="font-size:12px;font-weight:600;color:#555;margin-bottom:6px">
            📋 Copy this link and send it to them:
          </div>
          <div style="display:flex;gap:8px;align-items:center">
            <input id="invite-link" type="text" readonly
                   style="flex:1;padding:7px 10px;border:1.5px solid #c0cce8;border-radius:6px;
                          font-size:12px;background:white;color:#111;outline:none">
            <button onclick="copyInviteLink()"
                    style="padding:7px 12px;background:#111;color:white;border:none;
                           border-radius:6px;font-size:12px;cursor:pointer;white-space:nowrap">
              Copy
            </button>
          </div>
        </div>
      </div>
    </div>
  </div>

  <div id="settings-saved" style="display:none;color:#16a34a;font-size:13px;margin-top:8px">✓ Saved</div>

  <div class="settings-section">
    <div class="settings-label">Find new creators</div>
    <div class="settings-desc">Scrape tagged posts from all brands above, score them, and add new prospects to your queue.</div>
    <div style="display:flex;align-items:center;gap:16px;flex-wrap:wrap">
      <button id="settings-scrape-btn" onclick="settingsScrape()" style="padding:12px 28px;background:#111;color:white;border:none;border-radius:8px;font-size:15px;font-weight:600;cursor:pointer">
        🔍 Run Scrape
      </button>
      <span id="settings-scrape-msg" style="font-size:13px;color:#888"></span>
    </div>
    <div id="settings-scrape-progress" style="display:none;margin-top:16px">
      <div style="background:#f0f0f0;border-radius:99px;height:10px;overflow:hidden;margin-bottom:6px">
        <div id="settings-scrape-bar" style="height:100%;width:0%;background:#111;border-radius:99px;transition:width .5s ease"></div>
      </div>
      <div id="settings-scrape-stage" style="font-size:12px;color:#888">Starting…</div>
    </div>
  </div>
</div>

<div id="analysis" style="display:none;padding:80px 24px 40px;max-width:960px;margin:0 auto">
  <h2 style="font-size:20px;font-weight:700;margin-bottom:6px">Content Analysis</h2>
  <p style="font-size:13px;color:#888;margin-bottom:20px">Top posts from your highest-rated creators.</p>
  <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:24px">
    <div style="display:flex;gap:4px">
      <button class="analysis-filter-btn active" onclick="setAnalysisFilter('min_rating',4,this)">4+ Stars</button>
      <button class="analysis-filter-btn" onclick="setAnalysisFilter('min_rating',5,this)">5 Stars Only</button>
    </div>
    <div style="display:flex;gap:4px">
      <button class="analysis-filter-btn active" onclick="setAnalysisFilter('sort','video_views',this)">Most Views</button>
      <button class="analysis-filter-btn" onclick="setAnalysisFilter('sort','likes',this)">Most Likes</button>
      <button class="analysis-filter-btn" onclick="setAnalysisFilter('sort','comments',this)">Most Comments</button>
    </div>
    <div style="display:flex;gap:4px">
      <button class="analysis-filter-btn" onclick="setAnalysisFilter('days',30,this)">1 Month</button>
      <button class="analysis-filter-btn active" onclick="setAnalysisFilter('days',180,this)">6 Months</button>
      <button class="analysis-filter-btn" onclick="setAnalysisFilter('days',365,this)">1 Year</button>
      <button class="analysis-filter-btn" onclick="setAnalysisFilter('days',0,this)">All Time</button>
    </div>
    <button id="fetch-posts-btn" onclick="fetchPosts()"
      style="margin-left:auto;padding:9px 18px;background:#111;color:white;border:none;
             border-radius:8px;font-size:13px;font-weight:600;cursor:pointer">
      🔄 Fetch Latest Content
    </button>
  </div>
  <div id="analysis-error" style="display:none;background:#fee2e2;border:1px solid #fca5a5;border-radius:8px;padding:12px 16px;margin-bottom:16px;font-size:13px;color:#dc2626;font-weight:500"></div>
  <div id="analysis-progress" style="display:none;margin-bottom:20px">
    <div style="background:#f0f0f0;border-radius:99px;height:8px;overflow:hidden;margin-bottom:6px">
      <div id="analysis-bar" style="height:100%;width:0%;background:#111;border-radius:99px;transition:width .5s ease"></div>
    </div>
    <div id="analysis-stage" style="font-size:12px;color:#888">Fetching posts…</div>
  </div>
  <div id="analysis-results"></div>
</div>

<script>
// ── State ──────────────────────────────────────────────────
let allProspects = [];
let reviewedData = [];
let current = 0;
let profileWindow = null;
let started = false;
let sortCol = 'avg_rating', sortAsc = false;
let filterMin = 1, filterMax = 5, filterReach = false;

// ── Tab switching ──────────────────────────────────────────
const TABS = ['pipeline','discover','reviewed','shipping','partners','settings','analysis'];
function showTab(tab) {
  if (!TABS.includes(tab)) tab = tab === 'outreach' ? 'reviewed' : 'pipeline';
  TABS.forEach(t =>
    document.getElementById(t).style.display = 'none');
  document.getElementById(tab).style.display = tab==='discover' ? 'flex' : 'block';
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
  const idx = TABS.indexOf(tab);
  document.querySelectorAll('.tab-btn')[idx].classList.add('active');
  if (tab==='reviewed') loadReviewed();
  if (tab==='settings') loadSettings();
  if (tab==='analysis') loadAnalysis();
  if (tab==='shipping') loadShipping();
  if (tab==='partners') loadPartners();
  if (tab==='pipeline') loadPipeline();
  history.replaceState(null,'','/?tab='+tab);
}


// ── Pipeline: one stage per creator, shown everywhere ─────
let pipeData = null, pipeStage = null;
const PIPE = {};
function stageTag(u) {
  const p = PIPE[u];
  return p ? '<span class="stage-tag stage-' + p.stage + '" title="' + escH(p.detail || '') + '">' + escH(p.stage_label) + '</span>' : '';
}
async function loadPipe() {
  try {
    const r = await fetch('/api/pipeline');
    if (!r.ok) return;
    pipeData = await r.json();
    pipeData.creators.forEach(c => PIPE[c.username] = c);
    const n = pipeData.needs_you, tot = n.pick.length + n.pack.length + n.reply.length;
    const b = document.getElementById('pipe-badge');
    b.textContent = tot; b.style.display = tot ? 'inline' : 'none';
  } catch (e) {}
}
async function loadPipeline() {
  await loadPipe();
  if (pipeData) renderPipeline();
  if (reviewedData && reviewedData.length) renderTable();
}
function renderPipeline() {
  const n = pipeData.needs_you;
  const box = (key, title, sub, list, go) => list.length ? '<div class="pipe-need"><b>' + title + ' · ' + list.length + '</b>' +
    '<div class="o-meta" style="margin:2px 0 4px">' + sub + '</div><div>' + list.slice(0, 8).map(u => '@' + escH(u)).join(', ') +
    (list.length > 8 ? ' +' + (list.length - 8) + ' more' : '') + '</div>' + go + '</div>' : '';
  const needs = box('pick', '📦 Pick products', 'Address is in. Choose what goes in the box.', n.pick,
      '<button class="o-btn" onclick="showTab(\\'shipping\\')">Open Addresses</button>') +
    box('pack', '✅ Pack and ship', 'Products picked. Pack, buy labels, paste tracking.', n.pack,
      '<button class="o-btn" onclick="showTab(\\'shipping\\')">Open Addresses</button>') +
    box('reply', '💬 Replied, waiting on us', 'They wrote back and nobody has answered yet.', n.reply,
      '<button class="o-btn" onclick="pipePick(\\'talking\\')">Show them</button>');
  document.getElementById('pipe-needs').innerHTML = needs ? '<div class="o-section-title">Needs you</div><div class="pipe-needs">' + needs + '</div>' :
    '<div class="o-card" style="color:#166534">Nothing waiting on you right now.</div>';
  document.getElementById('pipe-stages').innerHTML = pipeData.stages.map(s =>
    '<button class="pipe-st' + (pipeStage === s.key ? ' on' : '') + (s.count ? '' : ' zero') + '" title="' + escH(s.help) + '" onclick="pipePick(\\'' + s.key + '\\')"><b>' + s.count + '</b><span>' + escH(s.label) + '</span></button>').join('');
  renderPipeList();
}
function pipePick(k) { pipeStage = pipeStage === k ? null : k; renderPipeline(); }
function renderPipeList() {
  const q = (document.getElementById('pipe-q').value || '').toLowerCase().replace('@', '');
  let rows = pipeData.creators;
  if (q) rows = rows.filter(c => c.username.toLowerCase().includes(q) || c.full_name.toLowerCase().includes(q));
  else if (pipeStage) rows = rows.filter(c => c.stage === pipeStage);
  else rows = rows.filter(c => !['not_contacted', 'not_interested', 'done'].includes(c.stage));
  const st = pipeData.stages.find(s => s.key === pipeStage);
  document.getElementById('pipe-title').textContent = q ? rows.length + ' found' :
    st ? st.label + ' · ' + rows.length + ' · ' + st.help : 'Everyone in motion · ' + rows.length + ' (click a stage to filter)';
  document.getElementById('pipe-list').innerHTML = rows.length ? rows.slice(0, 400).map(c =>
    '<div class="pipe-row"><div><b>' + escH(c.full_name || c.username) + '</b><br><a class="t-handle" href="' + escH(c.profile_url) + '" target="_blank">@' + escH(c.username) + '</a></div>' +
    '<div>★ ' + c.avg_rating + '</div><div class="o-meta">' + fmt(c.followers) + '</div>' +
    '<div>' + stageTag(c.username) + (c.unanswered ? ' <span class="stage-tag" style="background:#fee2e2;color:#991b1b">reply waiting</span>' : '') + '</div>' +
    '<div class="o-meta">' + escH([c.detail, c.since ? 'since ' + shortDate(c.since) : ''].filter(Boolean).join(' · ')) +
      (c.last_reply ? '<div class="o-reply">💬 ' + escH(c.last_reply) + '</div>' : '') + '</div>' +
    '<div>' + (['not_contacted', 'dmd', 'talking'].includes(c.stage) ?
      '<button class="o-btn" style="font-size:11px;padding:4px 8px" data-u="' + escH(c.username) + '" onclick="pipeNo(this.dataset.u)" title="Take them out of the pipeline">Not interested</button>' :
      c.stage === 'not_interested' ? '<button class="o-btn" style="font-size:11px;padding:4px 8px" data-u="' + escH(c.username) + '" onclick="pipeNo(this.dataset.u, true)">Undo</button>' : '') + '</div></div>').join('') :
    '<div style="padding:16px;color:#888">Nobody here.</div>';
}
async function pipeNo(u, undo) {
  await fetch('/api/update_row', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username: u, field: 'outreach_status', value: undo ? '' : 'not interested'})});
  loadPipeline();
}

// ── Shipping ───────────────────────────────────────────────
let shipData = null;
const SHIP_GROUPS = [
  ['needs products', '📦 Pick products', 'They sent an address. Tick what goes in their box.'],
  ['ready', '✅ Ready to pack', 'Print the packing list, buy labels on Pirate Ship, then paste tracking to mark shipped.'],
  ['shipped', '🚚 Shipped', 'A check-in DM goes out automatically a while after shipping.'],
  ['delivered', '📬 Delivered', 'They have it. Waiting to see if they post.'],
  ['posted', '📸 Posted', 'They posted about it.'],
  ['on hold', '⏸️ On hold', 'Outside the US. We only ship domestic for now, so nothing was sent to them.'],
  ['done', '✓ Done', 'Nothing more to do.'],
  ['awaiting address', '📮 Waiting for an address', "DM'd with products picked ahead. They move up to Ready to pack as soon as they send a US address."],
];
const SHIP_STAGE = {'needs products':'Not shipped: pick products', 'ready':'Not shipped: ready to pack', 'shipped':'Shipped',
  'delivered':'Delivered', 'posted':'Posted about it', 'on hold':'On hold', 'done':'Done', 'awaiting address':'Waiting for address'};
function shipStageSel(s) {
  return `<select class="ship-stage" onchange="shipStage(${s.prospect_id}, this)">` + SHIP_GROUPS.map(g =>
    `<option value="${g[0]}" ${g[0]===s.status?'selected':''}>${SHIP_STAGE[g[0]]}</option>`).join('') + `</select>`;
}
function shipStage(pid, el) {
  const s = shipData.shipments.find(x => x.prospect_id === pid);
  const body = {status: el.value};
  if (el.value === 'shipped' && !s.shipped_at) {
    const t = prompt('Tracking number? (leave blank if none)', s.tracking || '');
    if (t === null) { el.value = s.status; return; }
    body.tracking = t.trim();
  }
  shipSet(pid, body);
}

async function loadShipping() {
  const res = await fetch('/api/shipping');
  shipData = await res.json();
  renderShipping();
}

function shipBadge() {
  if (!shipData) return;
  const n = shipData.shipments.filter(s => s.status==='needs products').length;
  const b = document.getElementById('ship-badge');
  b.textContent = n; b.style.display = n ? 'inline-block' : 'none';
}

function shipAddr(s) {
  const l3 = [s.city, [s.state, s.zip].filter(Boolean).join(' ')].filter(Boolean).join(', ');
  return [s.name, s.address1, s.address2, l3, s.country !== 'US' ? s.country : ''].filter(Boolean).map(escH).join('<br>');
}

function renderShipping() {
  shipBadge();
  const S = shipData.shipments, cfg = shipData.config;
  const counts = {}; S.forEach(s => counts[s.status] = (counts[s.status]||0) + 1);
  document.getElementById('ship-summary').textContent = S.length ? SHIP_GROUPS.filter(g => counts[g[0]])
      .map(g => counts[g[0]] + ' ' + g[0]).join(' · ') : 'No addresses yet. They show up here as creators reply.';
  let html = '';
  for (const [st, title, sub] of SHIP_GROUPS) {
    const rows = S.filter(s => s.status === st);
    if (!rows.length) continue;
    const fold = st === 'awaiting address' || st === 'done';
    html += (fold ? `<details class="ship-group"><summary class="ship-gh" style="cursor:pointer">` : `<div class="ship-group"><div class="ship-gh">`) +
      `<div><b>${title}</b> <span class="o-meta">${rows.length}</span>
      <div class="o-sub">${sub}</div></div>`;
    if (st === 'ready') html += `<div style="display:flex;gap:8px">
        <button class="o-btn" onclick="shipExport('packing')">🖨️ Packing list</button>
        <button class="o-btn" onclick="shipExport('csv')">⬇️ Pirate Ship file</button></div>`;
    html += fold ? `</summary>` : `</div>`;
    for (const s of rows) {
      const lock = ['shipped','delivered','posted','done'].includes(st) ? 'disabled' : '';
      const prods = shipGroups(cfg.products).map(g => {
        const chosen = s.products.find(p => g.opts.includes(p));
        const sel = g.opts.length > 1 ? `<select class="ship-color" ${lock} onchange="shipToggle(${s.prospect_id}, this)">` +
            g.opts.map(o => `<option value="${escH(o)}" ${o === chosen ? 'selected' : ''}>${escH(o.split(' — ')[1] || o)}</option>`).join('') + `</select>` : '';
        return `<span class="ship-chk ship-pg"><label><input type="checkbox" ${chosen?'checked':''} ${lock}
          onchange="shipToggle(${s.prospect_id}, this)" value="${escH(g.opts[0])}"> ${escH(g.base)}${g.opts.length === 1 && g.opts[0].includes(' — ') ? ' — ' + escH(g.opts[0].split(' — ')[1]) : ''}</label> ${sel}</span>`;
      }).join('');
      const extra = s.products.filter(p => !cfg.products.includes(p)).map(p => lock ? `<span class="ship-pill">${escH(p)}</span>` :
          `<span class="ship-pill" title="Not in the product list, so it can't go on the Shopify order. Untick or re-pick it.">⚠️ ${escH(p)} <a href="#" onclick="shipDrop(${s.prospect_id}, ${escH(JSON.stringify(p))});return false">✕</a></span>`).join('');
      let actions = '';
      if (st === 'needs products' && s.address1) actions = `<button class="o-btn primary" id="pick-done-${s.prospect_id}" ${s.products.length ? '' : 'disabled'}
          onclick="shipSet(${s.prospect_id}, {status:'ready'})">Done picking → Ready to pack</button>`;
      const shopOrd = s.shopify_order_id ? `<a class="o-meta" target="_blank" href="https://admin.shopify.com/store/workbygravel/orders/${escH(String(s.shopify_order_id).split('/').pop())}">Shopify ${escH(s.shopify_order_name||'order')}</a>` : '';
      const trk = s.tracking ? (s.tracking_url ? `<a target="_blank" href="${escH(s.tracking_url)}">${escH(s.tracking)}</a>` : escH(s.tracking)) : '';
      if (st === 'ready') actions = (s.shopify_order_id ? `<span class="o-meta">${shopOrd} · buy the label in Shopify and tracking fills in here</span> ` : '') +
          `<input id="trk-${s.prospect_id}" class="ship-in" placeholder="Tracking number" value="${escH(s.tracking)}">
          <button class="o-btn primary" onclick="shipMark(${s.prospect_id})">Mark shipped</button>`;
      if (st === 'shipped' || st === 'delivered') actions = `<span class="o-meta">Shipped ${escH(shortDate(s.shipped_at))}${trk ? ' · ' + trk : ''}
          ${shopOrd ? ' · ' + shopOrd : ''}${s.tracking_dm_queued ? ' · tracking DM sent' : ''}${s.checkin_queued ? ' · check-in sent' : ''}</span>`;
      if (st === 'on hold') actions = `<button class="o-btn" onclick="shipSet(${s.prospect_id}, {status:'needs products', country:'US'})">Ship it anyway (it's US)</button>
          <button class="o-btn" onclick="shipSet(${s.prospect_id}, {status:'done'})">Dismiss</button>`;
      html += `<div class="ship-card">
        <div class="ship-who">
          ${s.image ? `<img src="${escH(s.image)}" onerror="this.style.display='none'">` : ''}
          <div><a href="https://instagram.com/${escH(s.username)}" target="_blank"><b>@${escH(s.username)}</b></a>
            ${s.avg_rating ? `<span class="ship-rate" title="${escH(s.rated_by||'')}">★ ${s.avg_rating}</span><span class="o-meta"> ${escH(s.rated_by||'')}</span>` : '<span class="o-meta">Not rated</span>'}
            <div class="o-meta">${(s.followers||0).toLocaleString()} followers</div>
            <div class="o-meta" style="margin-top:4px">${escH(s.bio)}</div>
            <div class="ship-act">${shipStageSel(s)}
              ${s.address1 ? `<button class="o-btn ship-star ${s.trusted?'on':''}" onclick="shipSet(${s.prospect_id}, {trusted: ${s.trusted?'false':'true'}})"
                 title="Trusted Partners get new product drops">${s.trusted ? '⭐ Trusted partner' : '☆ Make trusted partner'}</button>` : ''}</div>
            ${s.history && s.history.length ? `<div class="o-meta" style="margin-top:6px">Sent before: ${s.history.map(h => escH(h.products.join(', ')) + ' (' + escH(shortDate(h.shipped_at)) + ')').join('; ')}</div>` : ''}</div>
        </div>
        <div class="ship-addr">
          <div id="addr-view-${s.prospect_id}">${shipAddr(s)}
            <div><a href="#" onclick="shipEdit(${s.prospect_id});return false" class="o-meta">Edit address</a></div></div>
          <div id="addr-edit-${s.prospect_id}" style="display:none"></div>
          ${s.note ? `<div class="ship-note">${escH(s.note)}</div>` : ''}
          <details><summary class="o-meta">What they wrote</summary><div class="ship-raw">${escH(s.raw_text)}</div></details>
        </div>
        <div class="ship-prods">${prods}${extra}<div class="ship-act">${actions}</div></div>
      </div>`;
    }
    html += fold ? `</details>` : `</div>`;
  }
  document.getElementById('ship-list').innerHTML = html;
}

async function shipSet(pid, body) {
  const r = await fetch('/api/shipping/' + pid, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
  if (!r.ok) { alert((await r.json()).error || 'Save failed'); return; }
  await loadShipping();
}

function shipGroups(list) {
  const out = [];
  for (const p of list) {
    const base = p.split(' — ')[0];
    let g = out.find(x => x.base === base);
    if (!g) { g = {base, opts: []}; out.push(g); }
    g.opts.push(p);
  }
  return out;
}
async function shipDrop(pid, name) {
  const s = shipData.shipments.find(x => x.prospect_id === pid);
  shipSet(pid, {products: s.products.filter(p => p !== name), keep_status: true});
}
async function shipToggle(pid, el) {
  const card = el.closest('.ship-prods');
  const prods = [...card.querySelectorAll('.ship-pg')].filter(g => g.querySelector('input[type=checkbox]').checked)
      .map(g => { const c = g.querySelector('select'); return c ? c.value : g.querySelector('input').value; });
  const s = shipData.shipments.find(x => x.prospect_id === pid);
  const extra = s.products.filter(p => !shipData.config.products.includes(p));
  s.products = prods.concat(extra);
  // Save quietly so the card stays put while you tick more boxes.
  const r = await fetch('/api/shipping/' + pid, {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({products: s.products, keep_status: !(s.status === 'ready' && !s.products.length)})});
  if (!r.ok) { alert('Save failed, try again'); return; }
  const b = document.getElementById('pick-done-' + pid);
  if (b) b.disabled = !s.products.length;
  if (s.status === 'ready' && !s.products.length) loadShipping();
}

function shipMark(pid) {
  const t = document.getElementById('trk-' + pid).value.trim();
  if (!t && !confirm('Mark shipped without a tracking number?')) return;
  shipSet(pid, {tracking: t, status: 'shipped'});
}

const SHIP_FIELDS = [['name','Name'],['address1','Street'],['address2','Apt / unit'],['city','City'],['state','State'],['zip','ZIP'],['country','Country (2 letters)']];
function shipEdit(pid) {
  const s = shipData.shipments.find(x => x.prospect_id === pid);
  const box = document.getElementById('addr-edit-' + pid);
  box.innerHTML = SHIP_FIELDS.map(([k,l]) => `<input class="ship-in" data-k="${k}" placeholder="${l}" value="${escH(s[k])}">`).join('') +
    `<div class="o-actions"><button class="o-btn primary" onclick="shipSaveAddr(${pid})">Save</button>
     <button class="o-btn" onclick="renderShipping()">Cancel</button></div>`;
  box.style.display = 'block';
  document.getElementById('addr-view-' + pid).style.display = 'none';
}
function shipSaveAddr(pid) {
  const body = {};
  document.querySelectorAll('#addr-edit-' + pid + ' input').forEach(i => body[i.dataset.k] = i.value);
  shipSet(pid, body);
}

function shipExport(kind) {
  const ids = shipData.shipments.filter(s => s.status === 'ready').map(s => s.prospect_id).join(',');
  window.open(kind === 'csv' ? '/api/shipping/pirateship.csv?ids=' + ids : '/shipping/packing-list?ids=' + ids, '_blank');
}

function toggleShipSettings() {
  const el = document.getElementById('ship-settings');
  const open = el.style.display === 'none';
  el.style.display = open ? 'block' : 'none';
  if (open && shipData) {
    const c = shipData.config;
    document.getElementById('ship-products').value = c.products.join('\\n');
    document.getElementById('ship-thanks').value = c.thanks;
    document.getElementById('ship-checkin').value = c.checkin;
    document.getElementById('ship-tracking_msg').value = c.tracking_msg;
    document.getElementById('ship-auto_thanks').checked = !!c.auto_thanks;
    document.getElementById('ship-days').textContent = shipData.checkin_days;
  }
}
async function saveShipSettings() {
  const body = {
    products: document.getElementById('ship-products').value.split('\\n').map(x => x.trim()).filter(Boolean),
    thanks: document.getElementById('ship-thanks').value,
    checkin: document.getElementById('ship-checkin').value,
    tracking_msg: document.getElementById('ship-tracking_msg').value,
    auto_thanks: document.getElementById('ship-auto_thanks').checked,
  };
  const r = await fetch('/api/shipping/config', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify(body)});
  document.getElementById('ship-set-msg').textContent = r.ok ? '✓ Saved' : 'Save failed';
  await loadShipping();
}
fetch('/api/shipping').then(r => r.json()).then(d => { shipData = d; shipBadge(); }).catch(() => {});

// ── Trusted Partners ───────────────────────────────────────
const ptSel = new Set();
async function loadPartners() {
  const res = await fetch('/api/shipping');
  shipData = await res.json();
  shipBadge();
  renderPartners();
}
function renderPartners() {
  const P = shipData.shipments.filter(s => s.trusted);
  const list = document.getElementById('pt-list');
  document.getElementById('pt-drop').style.display = P.length ? 'block' : 'none';
  if (!P.length) {
    document.getElementById('pt-bar').textContent = '';
    list.innerHTML = `<div class="o-card o-sub">No trusted partners yet. On the Addresses tab, hit <b>☆ Make trusted partner</b> on anyone you click with.</div>`;
    return;
  }
  [...ptSel].forEach(id => { if (!P.some(s => s.prospect_id === id)) ptSel.delete(id); });
  document.getElementById('pt-prods').innerHTML = shipData.config.products.map(p =>
    `<label class="ship-chk"><input type="checkbox" class="pt-prod" value="${escH(p)}"> ${escH(p)}</label>`).join('');
  const all = P.every(s => ptSel.has(s.prospect_id));
  document.getElementById('pt-bar').innerHTML = `<label class="ship-chk" style="display:inline-flex"><input type="checkbox" ${all?'checked':''}
      onchange="ptAll(this.checked)"> Select all ${P.length}</label> <span id="pt-count">${ptSel.size} selected</span>`;
  list.innerHTML = P.map(s => {
    const where = [s.city, s.state].filter(Boolean).join(', ') || s.country;
    const sends = (s.history || []).length + (['shipped','delivered','posted','done'].includes(s.status) ? 1 : 0);
    const now = ['needs products','ready'].includes(s.status) ? `<span class="ship-pill">In the next box: ${escH(s.products.join(', ') || 'nothing picked')}</span>` : '';
    const past = [...(['shipped','delivered','posted','done'].includes(s.status) ? [{products: s.products, shipped_at: s.shipped_at}] : []), ...(s.history || [])];
    return `<div class="ship-card pt-card">
      <div class="ship-who"><input type="checkbox" class="pt-pick" style="width:auto" ${ptSel.has(s.prospect_id)?'checked':''}
          onchange="ptPick(${s.prospect_id}, this.checked)">
        ${s.image ? `<img src="${escH(s.image)}" onerror="this.style.display='none'">` : ''}
        <div><a href="https://instagram.com/${escH(s.username)}" target="_blank"><b>@${escH(s.username)}</b></a>
          <div class="o-meta">${(s.followers||0).toLocaleString()} followers${s.avg_rating ? ' · ★' + s.avg_rating : ''} · ${escH(where)}</div>
          <div class="o-meta">Stage: ${escH(SHIP_STAGE[s.status] || s.status)}</div></div></div>
      <div class="o-meta">${sends} package${sends===1?'':'s'} sent${past.length ? ':<br>' + past.map(h => escH(h.products.join(', ')) + (h.shipped_at ? ' (' + escH(shortDate(h.shipped_at)) + ')' : '')).join('<br>') : ''}</div>
      <div>${now}<div class="ship-act"><button class="o-btn" onclick="ptRemove(${s.prospect_id})">Remove from partners</button></div></div>
    </div>`;
  }).join('');
}
function ptPick(id, on) { on ? ptSel.add(id) : ptSel.delete(id); renderPartners(); }
function ptAll(on) { shipData.shipments.filter(s => s.trusted).forEach(s => on ? ptSel.add(s.prospect_id) : ptSel.delete(s.prospect_id)); renderPartners(); }
async function ptRemove(id) {
  if (!confirm('Remove from Trusted Partners? They stay on the Addresses tab.')) return;
  await fetch('/api/shipping/' + id, {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({trusted:false})});
  ptSel.delete(id); loadPartners();
}
async function sendDrop() {
  const prods = [...document.querySelectorAll('.pt-prod:checked')].map(i => i.value);
  const extra = document.getElementById('pt-extra').value.trim();
  if (extra) prods.push(extra);
  const msg = document.getElementById('pt-msg');
  if (!prods.length) { msg.textContent = 'Pick at least one product.'; return; }
  if (!ptSel.size) { msg.textContent = 'Select at least one partner.'; return; }
  if (!confirm(`Send ${prods.join(', ')} to ${ptSel.size} partner${ptSel.size===1?'':'s'}? They'll move to Ready to pack.`)) return;
  const r = await fetch('/api/shipping/drop', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({ids: [...ptSel], products: prods})});
  const d = await r.json();
  if (!r.ok) { msg.textContent = d.error || 'Failed'; return; }
  msg.textContent = `✓ ${d.added.length} added to Ready to pack` + (d.skipped.length ? ` · skipped ${d.skipped.map(x => (x.username ? '@' + x.username : 'one') + ' (' + x.why + ')').join(', ')}` : '');
  ptSel.clear(); document.getElementById('pt-extra').value = '';
  await loadPartners();
}

// ── Outreach ───────────────────────────────────────────────
let outreachData = null;
let outreachDrafting = 0;
const outreachPending = [];
const outreachQueued = new Set();
const AUTO_DRAFT_LIMIT = 10;  // auto-draft the top creators; the rest draft on click

function escH(v) {
  return String(v == null ? '' : v).replace(/[&<>"']/g, c =>
    ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]);
}

async function loadOutreach() {
  const res = await fetch('/api/outreach/queue');
  outreachData = await res.json();
  const b = document.getElementById('o-banner');
  if (!outreachData.agent_ready) {
    b.style.display = 'block';
    b.innerHTML = '<b>Agent not connected yet.</b> Add <code>ANTHROPIC_API_KEY</code> in Railway → your service → Variables, then refresh. You can still write your Playbook now.';
  } else b.style.display = 'none';
  const bp = outreachData.beeper || {};
  document.getElementById('o-beeper').innerHTML = !bp.configured ? '' :
    bp.online ? '🟢 Beeper connected · synced ' + (bp.minutes_ago < 1 ? 'just now' : bp.minutes_ago + ' min ago') +
      (bp.error ? ' · <span style="color:#dc2626">' + escH(bp.error) + '</span>' : '') :
    '⚪ Beeper helper offline' + (bp.last_seen ? ' (last sync ' + escH(bp.last_seen.slice(0, 16)) + ' UTC)' : '') +
      '. Messages you send via Beeper wait until your Mac is on with Beeper open.';
  document.getElementById('o-sub').textContent =
    'Creators rated ★' + outreachData.min_rating + '+ by the team. Write each DM yourself or let the agent draft it; it learns from every message you send.';
  const fd = document.getElementById('fd-text');
  if (document.activeElement !== fd && document.getElementById('fd-msg').textContent !== 'Unsaved changes') {
    fd.value = outreachData.first_dm_script || '';
  }
  renderOutreach();
  if (outreachData.agent_ready && outreachData.auto_draft) {
    outreachData.ready.slice(0, AUTO_DRAFT_LIMIT).filter(i => !i.draft).forEach(i => queueDraft(i.username));
  }
}

function renderOutreach() {
  const ready = outreachData.ready;
  const el = document.getElementById('o-ready');
  if (!ready.length) {
    el.innerHTML = '<div class="o-card" style="text-align:center;color:#888">Nothing to send right now. Rate more creators on Discover, or check back when follow-ups come due.</div>';
  } else {
    el.innerHTML = '<div class="o-section-title">Ready to send · ' + ready.length + '</div>' +
      ready.map((it, i) => outreachCard(it, i)).join('');
  }
  const w = outreachData.waiting;
  document.getElementById('o-waiting').innerHTML = w.length ?
    '<div class="o-section-title">Waiting · ' + w.length + '</div><div class="o-card">' +
    w.map(it => '<div class="o-wait-row"><span><b>' + escH(it.full_name || it.username) + '</b> <span class="o-meta">@' +
      escH(it.username) + '</span> ' + stageTag(it.username) +
      (it.reply ? '<div class="o-reply">💬 ' + escH(it.reply.text) + '</div>' : '') +
      '</span><span class="o-meta">' + escH(it.waiting) + '</span></div>').join('') +
    '</div>' : '';
}

function outreachCard(it, i) {
  const hist = (it.history || []).slice(0, 3).map(h =>
    '<div><span class="o-meta">' + escH((h.sent_at || '').slice(0, 10)) + ' · ' + escH(h.stage) + ':</span> ' + escH(h.final_text) + '</div>').join('');
  const mine = it.draft && !it.draft.draft;
  const beeper = (outreachData.beeper || {}).configured;
  const queued = it.draft && it.draft.status === 'queued';
  const body = queued ?
    '<textarea id="o-text-' + i + '" disabled>' + escH(it.draft.final_text) + '</textarea>' +
    '<div class="o-actions"><span class="o-meta">⏳ Queued, sends from your Beeper on the next sync (about every 2 min).</span>' +
      '<button class="o-btn" onclick="cancelSend(' + i + ')">Cancel</button></div>' :
    it.draft ?
    '<textarea id="o-text-' + i + '" placeholder="' + escH(mine ? 'Write your DM to ' + (it.full_name || it.username) + '. Script hint: ' + (it.script || '') : '') + '">' + escH(it.draft.draft) + '</textarea>' +
    '<div class="o-actions">' +
      (beeper ? '<button class="o-btn primary" onclick="sendBeeper(' + i + ')">📤 Send via Beeper</button>' : '') +
      '<button class="o-btn' + (beeper ? '' : ' primary') + '" onclick="copyAndOpen(' + i + ')">📋 Copy &amp; open DM</button>' +
      '<button class="o-btn" onclick="markSent(' + i + ')">✓ Mark sent</button>' +
      '<input class="o-guidance" id="o-guid-' + i + '" placeholder="Tell the agent what to change…" onkeydown="if(event.key===' + "'Enter'" + ')regenDraft(' + i + ')">' +
      '<button class="o-btn" onclick="regenDraft(' + i + ')">↻ Redraft</button>' +
      (mine ? '' : '<button class="o-btn" onclick="writeOwn(' + i + ')">✍️ Write my own instead</button>') +
      '<button class="o-btn" onclick="skipDraft(' + i + ')" title="Not now">Skip</button>' +
    '</div>' :
    '<div class="o-drafting" id="o-drafting-' + i + '">' + (outreachQueued.has(it.username) ? '🤖 Agent is drafting…' :
      '<div class="o-actions" style="margin-top:0"><button class="o-btn primary" onclick="writeMyself(' + i + ')">✍️ Write it myself</button>' +
      (outreachData.agent_ready ? '<button class="o-btn" onclick="draftOne(' + i + ')">🤖 Let the agent draft</button>' : '') +
      '<span class="o-meta">' + escH(it.script ? 'Script: ' + it.script : '') + '</span></div>') + '</div>';
  return '<div class="o-card" id="o-card-' + i + '">' +
    '<div class="o-card-top"><span class="o-name">' + escH(it.full_name || it.username) + '</span>' +
    '<a class="t-handle" href="' + escH(it.profile_url || ('https://instagram.com/' + it.username)) + '" target="_blank">@' + escH(it.username) + '</a>' +
    '<span class="o-stage">' + escH(it.stage_label) + '</span>' +
    '<span class="o-meta">★ ' + it.avg_rating + ' · ' + fmt(it.followers) + ' followers</span>' + stageTag(it.username) + '</div>' +
    foundViaHtml(it.found_via) +
    (it.stage === 'first_dm' && !queued ? '<div class="o-actions" style="margin:0 0 8px"><button class="o-btn primary" onclick="sendStock(' + i + ')" title="' + escH(outreachData.first_dm_script || '') + '">👋 Send \u201cdude you\u2019re so rad\u201d</button></div>' : '') +
    (it.stage === 'first_dm' && !it.history_checked ? '<div class="o-meta" style="color:#b45309;margin-bottom:6px">\u26a0\ufe0f Not checked for past @gravel DMs yet (the Mac checks new creators overnight).</div>' : '') +
    (it.notes ? '<div class="o-meta" style="margin-bottom:8px">📝 ' + escH(it.notes) + '</div>' : '') +
    (hist ? '<div class="o-history">' + hist + '</div>' : '') +
    (it.reply ? '<div class="o-reply">💬 They replied: ' + escH(it.reply.text) + '</div>' : '') +
    body + '<div class="o-err" id="o-err-' + i + '">' +
    escH(it.draft && it.draft.send_error ? 'Beeper couldn\u2019t send this: ' + it.draft.send_error : '') + '</div></div>';
}

async function sendStock(i) {
  const it = outreachData.ready[i];
  const res = await fetch('/api/outreach/send_stock', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username: it.username})});
  const d = await res.json();
  if (!d.ok) { document.getElementById('o-err-' + i).textContent = d.error; return; }
  it.draft = {id: d.id, status: 'queued', final_text: d.text, draft: d.text};
  document.getElementById('o-card-' + i).outerHTML = outreachCard(it, i);
}

async function sendBeeper(i) {
  const it = outreachData.ready[i];
  const text = document.getElementById('o-text-' + i).value;
  const res = await fetch('/api/outreach/send_beeper', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({id: it.draft.id, text})});
  const d = await res.json();
  if (!d.ok) { document.getElementById('o-err-' + i).textContent = d.error; return; }
  it.draft.status = 'queued'; it.draft.final_text = text; it.draft.send_error = '';
  document.getElementById('o-card-' + i).outerHTML = outreachCard(it, i);
}

async function cancelSend(i) {
  const it = outreachData.ready[i];
  await fetch('/api/outreach/unqueue', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({id: it.draft.id})});
  it.draft.status = 'draft'; it.draft.draft = it.draft.final_text || it.draft.draft;
  document.getElementById('o-card-' + i).outerHTML = outreachCard(it, i);
}

async function saveFirstDm() {
  const text = document.getElementById('fd-text').value;
  const res = await fetch('/api/outreach/playbook', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({scripts: {first_dm: text}})});
  document.getElementById('fd-msg').textContent = res.ok ? '✓ Saved' : 'Save failed, try again';
  if (res.ok) { outreachData.first_dm_script = text; outreachData.ready.forEach(it => { if (it.stage === 'first_dm') it.script = text; }); }
}

function shortDate(s) {
  if (!s) return '';
  const d = new Date(String(s).replace(' ', 'T'));
  if (isNaN(d)) return String(s).slice(0, 10);
  const opts = {month: 'short', day: 'numeric'};
  if (d.getFullYear() !== new Date().getFullYear()) opts.year = 'numeric';
  return d.toLocaleDateString(undefined, opts);
}

function dmCell(r) {
  const u = escH(r.username);
  if (!r.dm) {
    return '<button class="o-btn" style="padding:5px 10px;font-size:12px" data-u="' + u + '" onclick="openRowDm(this.dataset.u, this)">✍️ DM</button>';
  }
  const d = r.dm;
  const st = (r.outreach_status || '').toLowerCase();
  const tag = st === 'address received' ? '📦 Address received' : (d.replied ? '💬 Replied' : 'No reply yet');
  return '<div class="dm-done" title="' + d.sent_count + ' message' + (d.sent_count === 1 ? '' : 's') + ' from @gravel">✓ Messaged ' + escH(shortDate(d.first_sent)) + '</div>' +
    '<div class="dm-sub">' + tag + '</div>' +
    '<button class="o-btn" style="padding:3px 8px;font-size:11px;margin-top:4px" data-u="' + u + '" onclick="openRowDm(this.dataset.u, this)">View / follow up</button>';
}

function foundViaHtml(list) {
  if (!list || !list.length) return '';
  const follows = list.some(f => f.brand === 'gravel-follower');
  list = list.filter(f => f.brand !== 'gravel-follower' && f.brand !== 'added by hand');
  const badge = follows ? '<div class="found-via follower-badge-sm">✓ Already follows @gravel</div>' : '';
  if (!list.length) return badge;
  const parts = list.slice(0, 3).map(f => {
    const b = escH(f.brand);
    return f.post_url
      ? '<a href="' + escH(f.post_url) + '" target="_blank" title="Open the post where they tagged @' + b + '">@' + b + '</a>'
      : '<a href="https://www.instagram.com/' + encodeURIComponent(f.brand) + '/tagged/" target="_blank" title="@' + b + '\u2019s Tagged page">@' + b + '</a>';
  });
  const more = list.length > 3 ? ' +' + (list.length - 3) + ' more' : '';
  return badge + '<div class="found-via">🏷️ Tagged ' + parts.join(', ') + more + '</div>';
}

function fillTemplate(tpl, it) {
  const fn = ((it.full_name || '').trim().split(' ')[0] || it.username || '').trim();
  return (tpl || '').split('{first name}').join(fn).split('{First name}').join(fn).split('{name}').join(fn);
}

async function writeMyself(i) {
  const it = outreachData.ready[i];
  const res = await fetch('/api/outreach/manual', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username: it.username})});
  const d = await res.json();
  if (!d.ok) { document.getElementById('o-err-' + i).textContent = d.error; return; }
  it.draft = {id: d.id, draft: ''};
  document.getElementById('o-card-' + i).outerHTML = outreachCard(it, i);
  const t = document.getElementById('o-text-' + i);
  if (it.stage === 'first_dm' && outreachData.first_dm_script) {
    t.value = fillTemplate(outreachData.first_dm_script, it);
    const b = t.value.indexOf('[');
    t.focus();
    if (b >= 0) t.setSelectionRange(b, t.value.indexOf(']', b) + 1 || t.value.length);
  } else t.focus();
}

function writeOwn(i) {
  const t = document.getElementById('o-text-' + i);
  t.value = '';
  t.placeholder = 'Write your own DM. Script hint: ' + (outreachData.ready[i].script || '');
  t.focus();
}

function draftOne(i) {
  queueDraft(outreachData.ready[i].username);
  document.getElementById('o-drafting-' + i).textContent = '✍️ Agent is drafting…';
}

function queueDraft(username, guidance) {
  if (outreachQueued.has(username)) return;
  outreachQueued.add(username);
  outreachPending.push({username, guidance});
  pumpDrafts();
}

async function pumpDrafts() {
  while (outreachDrafting < 2 && outreachPending.length) {
    const job = outreachPending.shift();
    outreachDrafting++;
    requestDraft(job.username, job.guidance).finally(() => { outreachQueued.delete(job.username); outreachDrafting--; pumpDrafts(); });
  }
}

async function requestDraft(username, guidance) {
  const res = await fetch('/api/outreach/draft', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username, guidance: guidance || ''})});
  const d = await res.json();
  const i = outreachData.ready.findIndex(x => x.username === username);
  if (i < 0) return;
  if (d.ok) {
    outreachData.ready[i].draft = {id: d.id, draft: d.draft};
    const card = document.getElementById('o-card-' + i);
    if (card) card.outerHTML = outreachCard(outreachData.ready[i], i);
  } else {
    const dr = document.getElementById('o-drafting-' + i);
    if (dr) dr.textContent = '';
    const e = document.getElementById('o-err-' + i);
    if (e) e.textContent = d.error || 'Draft failed.';
  }
}

async function copyAndOpen(i) {
  const it = outreachData.ready[i];
  const text = document.getElementById('o-text-' + i).value;
  try { await navigator.clipboard.writeText(text); } catch (e) {}
  window.open('https://ig.me/m/' + encodeURIComponent(it.username), '_blank');
}

async function markSent(i) {
  const it = outreachData.ready[i];
  const text = document.getElementById('o-text-' + i).value;
  const res = await fetch('/api/outreach/sent', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({id: it.draft.id, text})});
  const d = await res.json();
  if (!d.ok) { document.getElementById('o-err-' + i).textContent = d.error; return; }
  loadOutreach();
}

async function regenDraft(i) {
  const it = outreachData.ready[i];
  const g = document.getElementById('o-guid-' + i);
  const guidance = g ? g.value : '';
  it.draft = null;
  document.getElementById('o-card-' + i).outerHTML = outreachCard(it, i);
  requestDraft(it.username, guidance);
}

async function skipDraft(i) {
  const it = outreachData.ready[i];
  await fetch('/api/outreach/skip', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({id: it.draft.id})});
  outreachData.ready.splice(i, 1);
  renderOutreach();
}

let playbookStages = [];
async function togglePlaybook() {
  const el = document.getElementById('o-playbook');
  if (el.style.display === 'block') { el.style.display = 'none'; return; }
  const res = await fetch('/api/outreach/playbook');
  const d = await res.json();
  playbookStages = d.stages;
  const pb = d.playbook;
  ['about','voice','sign_off','min_rating','nudge_days','max_followups'].forEach(k =>
    document.getElementById('pb-' + k).value = pb[k]);
  document.getElementById('pb-auto_draft').checked = !!pb.auto_draft;
  const learn = pb.learn_from_users || [];
  document.getElementById('pb-learn').innerHTML = (d.users || []).map(u =>
    '<label style="display:flex;align-items:center;gap:6px;text-transform:none;letter-spacing:0;font-size:13px;color:#444;margin:0">' +
    '<input type="checkbox" class="pb-learn-user" value="' + u.id + '" style="width:auto"' + (learn.includes(u.id) ? ' checked' : '') + '> ' +
    escH(u.name || u.email) + '</label>').join('');
  document.getElementById('pb-scripts').innerHTML = d.stages.map(s =>
    '<label>Script · ' + escH(s.label) + '</label><textarea id="pb-script-' + s.key + '">' + escH(pb.scripts[s.key] || '') + '</textarea>').join('');
  document.getElementById('o-learned').textContent =
    'Your scripts and voice. The agent follows these, and learns from the messages you choose below (' + d.examples_learned + ' so far).';
  el.style.display = 'block';
}

async function savePlaybook() {
  const body = {scripts: {}};
  ['about','voice','sign_off','min_rating','nudge_days','max_followups'].forEach(k =>
    body[k] = document.getElementById('pb-' + k).value);
  body.auto_draft = document.getElementById('pb-auto_draft').checked;
  body.learn_from_users = [...document.querySelectorAll('.pb-learn-user:checked')].map(x => parseInt(x.value));
  playbookStages.forEach(s => body.scripts[s.key] = document.getElementById('pb-script-' + s.key).value);
  const res = await fetch('/api/outreach/playbook', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify(body)});
  const msg = document.getElementById('pb-msg');
  msg.textContent = res.ok ? '✓ Saved. New drafts will use it.' : 'Save failed.';
  if (res.ok) loadOutreach();
}

// ── Settings ───────────────────────────────────────────────
let configData = {};

async function loadAutoDm() {
  const r = await fetch('/api/outreach/playbook');
  if (!r.ok) return;
  const pb = (await r.json()).playbook;
  document.getElementById('ad-on').checked = !!pb.auto_first_dm;
  document.getElementById('ad-min').value = pb.min_rating;
  document.getElementById('ad-text').value = pb.scripts.first_dm || '';
}
async function saveAutoDm() {
  const res = await fetch('/api/outreach/playbook', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({auto_first_dm: document.getElementById('ad-on').checked,
      min_rating: document.getElementById('ad-min').value,
      scripts: {first_dm: document.getElementById('ad-text').value}})});
  document.getElementById('ad-msg').textContent = res.ok ? '✓ Saved' : 'Save failed, try again';
}

async function loadSettings() {
  loadAutoDm();
  const res = await fetch('/api/config');
  configData = await res.json();
  document.getElementById('min_followers').value       = configData.min_followers;
  document.getElementById('max_followers').value       = configData.max_followers;
  document.getElementById('posts_per_brand').value     = configData.posts_per_brand;
  document.getElementById('min_engagement_rate').value = configData.min_engagement_rate;
  renderBrandChips();
  renderStatusChips();
  loadTeam();
}

function renderBrandChips() {
  const container = document.getElementById('brand-chips');
  container.innerHTML = (configData.target_brands || []).map(b => `
    <div class="brand-chip">
      @${b}
      <button onclick="removeBrand('${b}')" title="Remove">×</button>
    </div>`).join('');
}

function addBrand() {
  const input = document.getElementById('brand-input');
  const val = input.value.trim().replace(/^@/,'').toLowerCase();
  if (!val) return;
  if (!configData.target_brands.includes(val)) {
    configData.target_brands.push(val);
    renderBrandChips();
    saveConfig();
  }
  input.value = '';
  input.focus();
}

function removeBrand(brand) {
  configData.target_brands = configData.target_brands.filter(b => b !== brand);
  renderBrandChips();
  saveConfig();
}

function renderStatusChips() {
  const container = document.getElementById('status-chips');
  container.innerHTML = (configData.outreach_statuses || []).map(s => `
    <div class="brand-chip">
      ${s}
      <button onclick="removeStatus('${s}')" title="Remove">×</button>
    </div>`).join('');
}

function addStatus() {
  const input = document.getElementById('status-input');
  const val = input.value.trim().toLowerCase();
  if (!val) return;
  if (!configData.outreach_statuses) configData.outreach_statuses = [];
  if (!configData.outreach_statuses.includes(val)) {
    configData.outreach_statuses.push(val);
    renderStatusChips();
    saveConfig();
  }
  input.value = '';
  input.focus();
}

function removeStatus(status) {
  configData.outreach_statuses = configData.outreach_statuses.filter(s => s !== status);
  renderStatusChips();
  saveConfig();
}

// ── Team ───────────────────────────────────────────────────
async function loadTeam() {
  const res = await fetch('/api/users');
  const users = await res.json();
  const currentId = {{ user.id }};
  document.getElementById('team-list').innerHTML = users.map(u => `
    <div style="display:flex;align-items:center;justify-content:space-between;
                padding:10px 0;border-bottom:1px solid #f5f5f5">
      <div>
        <div style="font-size:14px;font-weight:600;color:#111">${u.name || '—'}</div>
        <div style="font-size:12px;color:#888">${u.email}</div>
      </div>
      ${u.id !== currentId ? `<button onclick="removeTeammate(${u.id},'${u.name||u.email}')"
        style="background:none;border:none;color:#ccc;cursor:pointer;font-size:18px"
        title="Remove">×</button>` : `<span style="font-size:11px;color:#aaa">you</span>`}
    </div>`).join('');
}

async function inviteTeammate() {
  const email = document.getElementById('new-email').value.trim();
  const msg   = document.getElementById('team-msg');
  const linkBox = document.getElementById('invite-link-box');
  if (!email) { msg.textContent = 'Enter an email address.'; return; }
  msg.style.color = '#888';
  msg.textContent = 'Generating invite…';
  linkBox.style.display = 'none';
  const res = await fetch('/api/invite_user', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({email})});
  const data = await res.json();
  if (data.ok) {
    msg.textContent = '';
    document.getElementById('new-email').value = '';
    document.getElementById('invite-link').value = data.invite_url;
    linkBox.style.display = 'block';
  } else {
    msg.style.color = '#dc2626';
    msg.textContent = data.error || 'Could not create invite.';
  }
}

function copyInviteLink() {
  const input = document.getElementById('invite-link');
  input.select();
  navigator.clipboard.writeText(input.value).then(() => {
    const btn = input.nextElementSibling;
    btn.textContent = 'Copied!';
    btn.style.background = '#16a34a';
    setTimeout(() => { btn.textContent = 'Copy'; btn.style.background = '#111'; }, 2000);
  });
}

async function removeTeammate(id, label) {
  if (!confirm(`Remove ${label} from the team?`)) return;
  const res = await fetch('/api/remove_user', {method:'POST',
    headers:{'Content-Type':'application/json'},
    body: JSON.stringify({id})});
  const data = await res.json();
  if (data.ok) loadTeam();
  else alert(data.error);
}

let saveTimer = null;
function saveConfig() {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(async () => {
    configData.min_followers       = parseInt(document.getElementById('min_followers').value) || 300;
    configData.max_followers       = parseInt(document.getElementById('max_followers').value) || 999999;
    configData.posts_per_brand     = parseInt(document.getElementById('posts_per_brand').value) || 500;
    configData.min_engagement_rate = parseFloat(document.getElementById('min_engagement_rate').value) || 0.01;
    await fetch('/api/config', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(configData)});
    const saved = document.getElementById('settings-saved');
    saved.style.display = 'block';
    setTimeout(() => saved.style.display = 'none', 2000);
  }, 600);
}

// ── Discover ───────────────────────────────────────────────
async function loadProspects() {
  const already = await checkExistingScrape();
  if (already) return;
  const res = await fetch('/api/prospects');
  allProspects = await res.json();
  // Start at first unrated
  current = allProspects.findIndex(p => p.rating == null || p.rating === '');
  if (current === -1) current = 0;
  const sub = document.getElementById('start-sub');
  const btn = document.getElementById('start-btn');
  sub.textContent = `${allProspects.length} unrated · ready to review`;
  if (allProspects.length === 0) {
    document.getElementById('start-icon').textContent = '🔍';
    document.getElementById('start-card').querySelector('h2').textContent = 'All caught up!';
    sub.textContent = "You've reviewed everyone. Search for new creators to keep going.";
    btn.textContent = 'Search for More Creators';
    btn.disabled = false;
    btn.onclick = startScrape;
  } else {
    btn.disabled = false;
  }
}

let pollTimer = null;

async function startScrape() {
  const res = await fetch('/api/scrape', {method: 'POST'});
  const data = await res.json();
  if (data.ok) {
    showScrapeProgress();
    pollScrapeStatus();
  } else {
    document.getElementById('start-sub').textContent = 'Error: ' + (data.error || 'Could not start.');
  }
}

function showScrapeProgress() {
  const card = document.getElementById('start-card');
  card.innerHTML = `
    <div id="start-icon" style="font-size:48px;margin-bottom:16px">🔍</div>
    <h2 style="font-size:20px;font-weight:700;margin-bottom:8px">Finding creators…</h2>
    <p id="scrape-stage" style="font-size:13px;color:#888;margin-bottom:20px">Starting up…</p>
    <div style="background:#f0f0f0;border-radius:99px;height:10px;overflow:hidden;margin-bottom:10px">
      <div id="scrape-bar" style="height:100%;width:0%;background:#111;border-radius:99px;transition:width .5s ease"></div>
    </div>
    <div id="scrape-pct" style="font-size:12px;color:#aaa;text-align:right">0%</div>
  `;
}

async function pollScrapeStatus() {
  try {
    const res = await fetch('/api/scrape/status');
    const s = await res.json();
    const bar = document.getElementById('scrape-bar');
    const stage = document.getElementById('scrape-stage');
    const pct = document.getElementById('scrape-pct');
    if (bar) bar.style.width = s.pct + '%';
    if (stage) stage.textContent = s.stage || 'Running…';
    if (pct) pct.textContent = s.pct + '%';
    if (s.pct === 100) {
      document.getElementById('start-icon').textContent = '🎉';
      document.getElementById('start-card').querySelector('h2').textContent = 'Done!';
      stage.textContent = s.stage || 'New creators are ready.';
      const btn = document.createElement('button');
      btn.id = 'start-btn';
      btn.style.cssText = 'margin-top:20px;padding:12px 28px;background:#111;color:white;border:none;border-radius:8px;font-size:15px;font-weight:600;cursor:pointer;width:100%';
      btn.textContent = 'Start Reviewing';
      btn.onclick = () => location.reload();
      document.getElementById('start-card').appendChild(btn);
      return;
    }
    // Show live count if available in stage text
    const startSub = document.getElementById('start-sub');
    if (startSub && s.stage && s.stage.includes('inserted')) startSub.textContent = s.stage;
    if (s.error) {
      document.getElementById('start-icon').textContent = '⚠️';
      stage.textContent = 'Error: ' + s.error;
      return;
    }
    pollTimer = setTimeout(pollScrapeStatus, 3000);
  } catch(e) {
    pollTimer = setTimeout(pollScrapeStatus, 5000);
  }
}

async function settingsScrape() {
  const btn = document.getElementById('settings-scrape-btn');
  const msg = document.getElementById('settings-scrape-msg');
  const prog = document.getElementById('settings-scrape-progress');
  const bar = document.getElementById('settings-scrape-bar');
  const stage = document.getElementById('settings-scrape-stage');
  btn.disabled = true;
  btn.textContent = '⏳ Starting…';
  msg.textContent = '';
  const res = await fetch('/api/scrape', {method:'POST'});
  const data = await res.json();
  if (!data.ok) { btn.disabled=false; btn.textContent='🔍 Run Scrape'; msg.textContent='Error: '+(data.error||'Could not start.'); return; }
  prog.style.display = 'block';
  async function poll() {
    try {
      const s = await (await fetch('/api/scrape/status')).json();
      bar.style.width = s.pct+'%';
      stage.textContent = s.stage || 'Running…';
      if (s.pct === 100) { btn.disabled=false; btn.textContent='🔍 Run Scrape'; msg.textContent='✓ Done! Go to Discover tab to review new creators.'; return; }
      if (s.error) { btn.disabled=false; btn.textContent='🔍 Run Scrape'; stage.textContent='Error: '+s.error; return; }
      setTimeout(poll, 3000);
    } catch(e) { setTimeout(poll, 5000); }
  }
  poll();
}

// Resume polling if scrape was already running when page loaded
async function checkExistingScrape() {
  const res = await fetch('/api/scrape/status');
  const s = await res.json();
  if (s.running || s.pct > 0) {
    showScrapeProgress();
    pollScrapeStatus();
    return true;
  }
  return false;
}

function startReviewing() {
  started = true;
  document.getElementById('start-screen').style.display = 'none';
  document.getElementById('card-container').style.display = 'block';
  document.getElementById('buttons').style.display = 'flex';
  document.getElementById('reach-btn').style.display = 'inline-block';
  document.getElementById('counter').style.display = 'block';
  document.getElementById('hint').style.display = 'block';
  showCard();
  updateCounter();
}

function fmt(n) {
  if (n >= 1000000) return (n/1000000).toFixed(1)+'M';
  if (n >= 1000) return (n/1000).toFixed(1)+'K';
  return n;
}

function imageGrid(images) {
  if (!images || !images.length) return '';
  // Instagram CDN URLs are blocked cross-origin — show count placeholder instead
  const n = Math.min(images.length, 6);
  const cells = Array(6).fill(0).map((_,i) =>
    `<div class="image-grid-placeholder" style="font-size:11px;color:#bbb">${i<n?'📷':''}</div>`
  );
  return `<div class="image-grid">${cells.join('')}</div>`;
}

function openProfileWindow(url) {
  const w=680, h=window.screen.height, left=window.screen.width-w;
  const features = `width=${w},height=${h},left=${left},top=0,scrollbars=yes,resizable=yes`;
  // window.open with a named target: if the window is already open it navigates
  // it (no popup blocker). If it's closed, it opens a new one (needs user gesture).
  const win = window.open(url, 'gravel_ig', features);
  if (win) {
    profileWindow = win;
    win.focus();
    document.getElementById('popup-blocked-msg').style.display = 'none';
  } else {
    // Popup was blocked — show a one-time message so user can allow it
    document.getElementById('popup-blocked-msg').style.display = 'block';
    profileWindow = null;
  }
}

function closeProfileWindow() {
  try {
    if (profileWindow && !profileWindow.closed) profileWindow.close();
  } catch(e) {}
  profileWindow = null;
}

function showCard(skipPopup) {
  const container = document.getElementById('card-container');
  container.innerHTML = '';

  if (current >= allProspects.length) {
    container.style.display = 'none';
    document.getElementById('buttons').style.display = 'none';
    document.getElementById('reach-btn').style.display = 'none';
    document.getElementById('done-screen').style.display = 'block';
    closeProfileWindow();
    return;
  }

  const p = allProspects[current];
  const initial = (p.username||'?')[0].toUpperCase();
  const srcTokens = (p.source_brands_str||'').split(',').map(b=>b.trim()).filter(Boolean);
  const isFollower = srcTokens.includes('gravel-follower');
  const brandList = srcTokens.filter(b => b !== 'gravel-follower' && b !== 'added by hand');
  const followerBadge = isFollower
    ? `<div class="follower-badge">✓ Already follows @gravel</div>`
    : '';
  const brandLine = brandList.length
    ? `<div style="font-size:11px;color:#aaa;margin-bottom:4px">Found via ${brandList.map(b=>'@'+b).join(', ')}</div>`
    : (srcTokens.includes('added by hand') ? `<div style="font-size:11px;color:#aaa;margin-bottom:4px">Added by hand</div>` : '');

  const card = document.createElement('div');
  card.className = 'card';
  card.innerHTML = `
    <div class="overlay-label overlay-yes" id="ov-yes">LIKE</div>
    <div class="overlay-label overlay-no"  id="ov-no">PASS</div>
    <div class="card-score">Score: ${p.score||0}</div>
    <div class="card-avatar">${initial}</div>
    <div class="card-name">${p.full_name||p.username}</div>
    <div class="card-handle"><a href="${p.profile_url}" target="gravel_ig" onclick="openProfileWindow('${p.profile_url}');return false;">@${p.username}</a></div>
    ${followerBadge}
    ${brandLine}
    <div class="card-stats">
      <div class="stat"><span class="stat-value">${fmt(p.followers)}</span><span class="stat-label">Followers</span></div>
      <div class="stat"><span class="stat-value">${fmt(p.following)}</span><span class="stat-label">Following</span></div>
      <div class="stat"><span class="stat-value">${p.posts_count||0}</span><span class="stat-label">Posts</span></div>
    </div>
    <div class="card-bio">${p.bio||'No bio'}</div>
  `;
  setupDrag(card);
  container.appendChild(card);
  if (started && !skipPopup) openProfileWindow(p.profile_url);
}

function updateCounter() {
  const unrated = allProspects.filter(p => p.rating==null||p.rating==='').length;
  document.getElementById('counter').textContent = `${allProspects.length - unrated} / ${allProspects.length} reviewed`;
}

function openProfile() {
  if (current < allProspects.length) openProfileWindow(allProspects[current].profile_url);
}

async function rate(value, bigReach) {
  if (current >= allProspects.length) return;
  const p = allProspects[current];
  p.rating = value;
  fetch('/api/rate', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username: p.username, rating: value, big_reach: !!bigReach})});

  const next = allProspects[current + 1];
  if (next) {
    const igW=680, igH=window.screen.height, igLeft=window.screen.width-680;
    profileWindow = window.open(next.profile_url, 'gravel_ig',
      `width=${igW},height=${igH},left=${igLeft},top=0,scrollbars=yes,resizable=yes`);
  } else {
    closeProfileWindow();
  }

  const card = document.querySelector('.card');
  if (card) {
    card.classList.add(value >= 1 ? 'fly-right' : 'fly-left');
    setTimeout(() => { current++; showCard(true); updateCounter(); }, 280);
  }
}

function swipe(dir) { rate(dir==='right' ? 4 : 0); }

async function excludeAccount() {
  if (current >= allProspects.length) return;
  const p = allProspects[current];
  fetch('/api/exclude', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username: p.username, reason: 'brand'})});
  closeProfileWindow();
  const card = document.querySelector('.card');
  if (card) {
    card.classList.add('fly-left');
    setTimeout(() => { current++; showCard(false); updateCounter(); }, 280);
  }
}

document.addEventListener('keydown', e => {
  if (['INPUT','TEXTAREA','SELECT'].includes(document.activeElement.tagName)) return;
  if (e.key==='ArrowLeft')  swipe('left');
  else if (e.key==='ArrowRight') swipe('right');
  else if (e.key==='ArrowUp') openProfile();
  else if (['1','2','3','4','5'].includes(e.key)) rate(parseInt(e.key));
  else if (e.key.toLowerCase()==='b' && !e.metaKey && !e.ctrlKey && !e.altKey && started &&
           document.getElementById('discover').style.display !== 'none') rate(2, true);
});

function setupDrag(card) {
  let startX=0, currentX=0;
  const ovY = card.querySelector('#ov-yes');
  const ovN = card.querySelector('#ov-no');
  card.addEventListener('mousedown', e=>{ startX=e.clientX; card.classList.add('dragging'); });
  document.addEventListener('mousemove', e=>{
    if (!card.classList.contains('dragging')) return;
    currentX = e.clientX - startX;
    card.style.transform = `translateX(${currentX}px) rotate(${currentX*.05}deg)`;
    const pct = Math.min(Math.abs(currentX)/100,1);
    ovY.style.opacity = currentX>0 ? pct : 0;
    ovN.style.opacity = currentX<0 ? pct : 0;
  });
  document.addEventListener('mouseup', ()=>{
    if (!card.classList.contains('dragging')) return;
    card.classList.remove('dragging');
    if (Math.abs(currentX)>100) swipe(currentX>0?'right':'left');
    else { card.style.transform=''; ovY.style.opacity=0; ovN.style.opacity=0; }
  });
}

// ── Reviewed tab ───────────────────────────────────────────
let reviewedUsers = [];

function askLinkRating() {
  const v = document.getElementById('add-link-url').value.trim();
  const msg = document.getElementById('add-link-msg');
  if (!v) { msg.textContent = 'Paste a link first.'; return; }
  msg.textContent = '';
  document.getElementById('add-link-btn').style.display = 'none';
  document.getElementById('add-link-rate').style.display = 'flex';
}
function cancelLink() {
  document.getElementById('add-link-rate').style.display = 'none';
  document.getElementById('add-link-btn').style.display = '';
}
async function submitLink(rating, bigReach) {
  const input = document.getElementById('add-link-url');
  const msg = document.getElementById('add-link-msg');
  cancelLink();
  msg.textContent = 'Adding…';
  try {
    const r = await fetch('/api/add-by-link', {method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({url: input.value.trim(), rating: rating, big_reach: !!bigReach})});
    const d = await r.json();
    if (!d.ok) { msg.textContent = d.error || 'Something went wrong.'; return; }
    const f = d.followers ? ' · ' + Number(d.followers).toLocaleString() + ' followers' : '';
    msg.textContent = (d.created ? 'Added @' : 'Already in the app, rated @') + d.username + ' a ' + d.rating + f + (d.big_reach ? ' · 📣 big following, sending anyway' : '');
    input.value = '';
    loadReviewed();
  } catch (e) {
    msg.textContent = 'Something went wrong. Try again.';
  }
}
async function loadReviewed() {
  try {
    // Also fetch config so outreach_statuses dropdowns are populated
    const [revRes, cfgRes] = await Promise.all([
      fetch('/api/reviewed'),
      fetch('/api/config')
    ]);
    const data = await revRes.json();
    if (Object.keys(configData).length === 0) {
      configData = await cfgRes.json();
    }
    reviewedUsers = data.users     || [];
    reviewedData  = data.prospects || [];
    console.log('loadReviewed: got', reviewedData.length, 'prospects,', reviewedUsers.length, 'users');
    document.getElementById('reviewed-count').textContent = reviewedData.length + ' profiles';
    renderTable();
  } catch(e) {
    console.error('loadReviewed failed:', e);
    document.getElementById('reviewed-count').textContent = 'Error loading data — see console';
  }
}

function setFilter(btn) {
  document.querySelectorAll('.filter-btn').forEach(b=>b.classList.remove('active'));
  btn.classList.add('active');
  filterMin = parseInt(btn.dataset.min);
  filterMax = parseInt(btn.dataset.max);
  filterReach = !!btn.dataset.reach;
  renderTable();
}

async function toggleReach(username) {
  const r = reviewedData.find(x => x.username === username);
  if (!r) return;
  const res = await fetch('/api/big-reach', {method: 'POST', headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({username: username, on: !r.big_reach})});
  const d = await res.json();
  if (d.ok) { r.big_reach = d.big_reach; renderTable(); }
}

function sortBy(col) {
  if (sortCol===col) sortAsc=!sortAsc; else { sortCol=col; sortAsc=false; }
  renderTable();
}

function renderTable() {
  const q = document.getElementById('search').value.toLowerCase();
  let rows = reviewedData.filter(r => {
    const rating = parseFloat(r.avg_rating)||0;
    if (rating < filterMin || rating > filterMax) return false;
    if (filterReach && !r.big_reach) return false;
    if (q && !`${r.full_name} ${r.username}`.toLowerCase().includes(q)) return false;
    if (document.getElementById('hide-messaged').checked && r.dm) return false;
    return true;
  });

  rows.sort((a,b)=>{
    let va=a[sortCol]??0, vb=b[sortCol]??0;
    if (typeof va==='string') va=va.toLowerCase();
    if (typeof vb==='string') vb=vb.toLowerCase();
    return sortAsc ? (va>vb?1:-1) : (va<vb?1:-1);
  });

  // Dynamic user-rating column headers — just one Avg column now
  const currentId = {{ user.id }};
  const thead = document.querySelector('#reviewed table thead tr');
  thead.innerHTML = `
    <th onclick="sortBy('full_name')">Name</th>
    <th onclick="sortBy('followers')">Followers</th>
    <th onclick="sortBy('avg_rating')">Rating</th>
    <th>Status</th><th>Notes</th>
    <th onclick="sortBy('score')">Score</th><th>DM</th><th></th>`;

  const tbody = document.getElementById('reviewed-tbody');
  tbody.innerHTML = rows.map(r => {
    const avg = r.avg_rating || 0;
    const avgColor = avg>=4?'#16a34a':avg>=2?'#f59e0b':'#aaa';

    const tooltipHtml = reviewedUsers.map(function(u) {
      const val = (r.ratings && r.ratings[u.id]) || null;
      const name = u.name || u.email.split('@')[0];
      const stars = val ? '★'.repeat(val) + '☆'.repeat(5-val) : '—';
      return '<div><span style="color:#ccc;font-size:11px">' + name + '</span> <span style="color:#fff">' + stars + '</span></div>';
    }).join('');


    return `<tr>
      <td>
        <div class="t-name">${r.full_name||r.username}</div>
        <a class="t-handle" href="${r.profile_url}" target="_blank">@${r.username}</a>
        ${foundViaHtml(r.found_via)}
      </td>
      <td class="t-followers">${fmt(r.followers)}</td>
      <td>
        <div class="avg-rating-cell" style="position:relative;display:inline-block">
          <span style="font-weight:700;color:${avgColor};cursor:default">${avg}</span>
          <div class="avg-tooltip">${tooltipHtml}</div>
        </div>
        ${avg < 3 || r.big_reach ? `<div><button class="reach-toggle ${r.big_reach ? 'on' : ''}" onclick="toggleReach('${r.username}')"
          title="${r.big_reach ? 'They get the DM and a box whatever the rating. Click to turn off.' : 'Not a great fit but a big following? Click to send them stuff anyway.'}">📣 ${r.big_reach ? 'Sending anyway' : 'Send anyway'}</button></div>` : ''}
      </td>
      <td class="t-status">${stageTag(r.username)}</td>
      <td class="t-notes">
        <input type="text" value="${(r.notes||'').replace(/"/g,'&quot;')}" placeholder="Add note…"
          onblur="updateField('${r.username}','notes',this.value)"
          onkeydown="if(event.key==='Enter')this.blur()">
      </td>
      <td style="color:#888">${r.score||0}</td>
      <td>${dmCell(r)}</td>
      <td>
        <button onclick="excludeFromReviewed('${r.username}')"
          style="padding:4px 10px;border:1.5px solid #e0e0e0;border-radius:12px;background:white;
                 font-size:11px;font-weight:600;color:#aaa;cursor:pointer;white-space:nowrap"
          onmouseover="this.style.borderColor='#111';this.style.color='#111'"
          onmouseout="this.style.borderColor='#e0e0e0';this.style.color='#aaa'"
          title="Mark as brand/not relevant — removes from all queues">🏢 Brand</button>
      </td>
    </tr>`;
  }).join('');
}

// ── Write a DM straight from the Reviewed table ───────────
const rowDm = {};

async function openRowDm(username, btn) {
  const tr = btn.closest('tr');
  const next = tr.nextElementSibling;
  if (next && next.classList.contains('dm-row')) { next.remove(); return; }
  const res = await fetch('/api/outreach/manual', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username})});
  const d = await res.json();
  const row = document.createElement('tr');
  row.className = 'dm-row';
  const key = 'dm-' + username.replace(/[^a-zA-Z0-9]/g, '_');
  if (!d.ok) {
    const r = (reviewedData || []).find(x => x.username === username) || {};
    const st = (r.outreach_status || '').toLowerCase();
    const why = st === 'address received' ? 'They sent their address, so the next step is shipping. Set their status to "shipped" when it goes out.' : d.error;
    const hist = r.dm ? '<div class="o-history"><div style="font-weight:600;color:#555;margin-bottom:4px">Already messaged by @gravel (' + r.dm.sent_count + ')' + (r.dm.replied ? ' \u00b7 they replied' : '') + '</div>' +
      r.dm.history.map(h => '<div><span class="o-meta">' + escH(shortDate(h.sent_at)) + ':</span> ' + escH(h.text) + '</div>').join('') + '</div>' : '';
    row.innerHTML = '<td colspan="8" style="background:#fafafa;padding:12px 14px">' + hist + '<span class="o-meta">' + escH(why) + '</span></td>';
    tr.after(row); return;
  }
  rowDm[username] = d;
  const text = d.text || fillTemplate(d.script, d);
  const queued = d.status === 'queued';
  row.innerHTML = '<td colspan="8" style="background:#fafafa;padding:12px 14px">' +
    (d.dm ? '<div class="o-history"><div style="font-weight:600;color:#555;margin-bottom:4px">Already messaged by @gravel (' + d.dm.sent_count + ')' + (d.dm.replied ? ' · they replied' : ' · no reply yet') + '</div>' +
      d.dm.history.map(h => '<div><span class="o-meta">' + escH(shortDate(h.sent_at)) + ':</span> ' + escH(h.text) + '</div>').join('') + '</div>' : '') +
    '<div class="o-meta" style="margin-bottom:6px"><span class="o-stage">' + escH(d.stage_label) + '</span> to @' + escH(username) + '</div>' +
    '<textarea id="' + key + '-text" ' + (queued ? 'disabled ' : '') + 'style="width:100%;min-height:80px;border:1.5px solid #e8e8e8;border-radius:8px;padding:10px 12px;font-size:14px;line-height:1.5;font-family:inherit;resize:vertical;outline:none">' + escH(text) + '</textarea>' +
    '<div class="o-actions">' + (queued ?
      '<span class="o-meta">⏳ Queued, sends from your Beeper on the next sync.</span><button class="o-btn" data-u="' + escH(username) + '" onclick="rowCancel(this.dataset.u)">Cancel</button>' :
      (d.stage === 'first_dm' ? '<button class="o-btn primary" data-u="' + escH(username) + '" onclick="rowStock(this.dataset.u)">👋 Send \u201cdude you\u2019re so rad\u201d</button>' : '') +
      (d.beeper_configured ? '<button class="o-btn primary" data-u="' + escH(username) + '" onclick="rowBeeper(this.dataset.u)">📤 Send via Beeper</button>' : '') +
      '<button class="o-btn' + (d.beeper_configured ? '' : ' primary') + '" data-u="' + escH(username) + '" onclick="rowCopy(this.dataset.u)">📋 Copy &amp; open DM</button>' +
      '<button class="o-btn" data-u="' + escH(username) + '" onclick="rowSent(this.dataset.u)">✓ Mark sent</button>') +
      '<span class="o-meta" id="' + key + '-msg">' + escH(d.send_error ? 'Beeper couldn\u2019t send this: ' + d.send_error : '') + '</span></div></td>';
  tr.after(row);
  const t = document.getElementById(key + '-text');
  if (!queued) {
    t.focus();
    const b = t.value.indexOf('[');
    if (b >= 0) t.setSelectionRange(b, t.value.indexOf(']', b) + 1 || t.value.length);
  }
}

function rowKey(u) { return 'dm-' + u.replace(/[^a-zA-Z0-9]/g, '_'); }

async function rowCopy(u) {
  try { await navigator.clipboard.writeText(document.getElementById(rowKey(u) + '-text').value); } catch (e) {}
  window.open('https://ig.me/m/' + encodeURIComponent(u), '_blank');
  document.getElementById(rowKey(u) + '-msg').textContent = 'Copied. After you send it on Instagram, click Mark sent.';
}

async function rowSent(u) {
  const res = await fetch('/api/outreach/sent', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({id: rowDm[u].id, text: document.getElementById(rowKey(u) + '-text').value})});
  const d = await res.json();
  if (!d.ok) { document.getElementById(rowKey(u) + '-msg').textContent = d.error; return; }
  loadReviewed();
}

async function rowStock(u) {
  const res = await fetch('/api/outreach/send_stock', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username: u})});
  const d = await res.json();
  const msg = document.getElementById(rowKey(u) + '-msg');
  if (!d.ok) { msg.textContent = d.error; return; }
  rowDm[u].id = d.id;
  const t = document.getElementById(rowKey(u) + '-text');
  t.value = d.text; t.disabled = true;
  msg.textContent = '⏳ Queued, sends from your Beeper within about 2 minutes.';
}

async function rowBeeper(u) {
  const res = await fetch('/api/outreach/send_beeper', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({id: rowDm[u].id, text: document.getElementById(rowKey(u) + '-text').value})});
  const d = await res.json();
  const msg = document.getElementById(rowKey(u) + '-msg');
  if (!d.ok) { msg.textContent = d.error; return; }
  document.getElementById(rowKey(u) + '-text').disabled = true;
  msg.textContent = '⏳ Queued, sends from your Beeper within about 2 minutes. Status updates after it sends.';
}

async function rowCancel(u) {
  await fetch('/api/outreach/unqueue', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({id: rowDm[u].id})});
  loadReviewed();
}

async function excludeFromReviewed(username) {
  if (!confirm(`Mark @${username} as a brand and remove from all queues?`)) return;
  await fetch('/api/exclude', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username, reason: 'brand'})});
  reviewedData = reviewedData.filter(r => r.username !== username);
  renderTable();
}

function updateField(username, field, value) {
  fetch('/api/update_row', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username, field, value})});
  const row = reviewedData.find(r=>r.username===username);
  if (row) { row[field]=value; renderTable(); }
}

function updateRating(username, value) {
  fetch('/api/update_row', {method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({username, field:'rating', value})});
  const row = reviewedData.find(r=>r.username===username);
  const currentId = {{ user.id }};
  if (row) {
    if (!row.ratings) row.ratings = {};
    row.ratings[currentId] = value;
    const vals = Object.values(row.ratings).filter(v=>v);
    row.avg_rating = vals.length ? Math.round(vals.reduce((a,b)=>a+b,0)/vals.length*10)/10 : 0;
    renderTable();
  }
}

function hoverStars(el, n) {
  [...el.parentElement.children].forEach((s,i)=>{
    s.textContent=i<n?'★':'☆'; s.style.color=i<n?'#f59e0b':'#ddd';
  });
}
function unhoverStars(el, current) {
  [...el.parentElement.children].forEach((s,i)=>{
    s.textContent=i<current?'★':'☆'; s.style.color=i<current?'#f59e0b':'#ddd';
  });
}

// ── Analysis ───────────────────────────────────────────────
let analysisFilters = {min_rating: 4, sort: 'video_views', days: 180};
let analysisPollTimer = null;

function setAnalysisFilter(key, value, btn) {
  analysisFilters[key] = value;
  btn.closest('div').querySelectorAll('.analysis-filter-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  loadAnalysis();
}

async function loadAnalysis() {
  const {min_rating, sort, days} = analysisFilters;
  const res = await fetch('/api/analysis?min_rating=' + min_rating + '&sort=' + sort + '&days=' + days);
  const data = await res.json();
  const container = document.getElementById('analysis-results');
  if (!container) return;
  const isEmpty = Array.isArray(data) ? data.length === 0 : (!data.length);
  if (isEmpty || data.error) {
    const totalPosts = data.total_posts || 0;
    const msg = totalPosts > 0
      ? 'No posts match the current filters — try "All Time" or a lower star rating. (' + totalPosts + ' posts in database)'
      : 'No posts yet — click "Fetch Latest Content" to pull posts from Instagram for your top-rated creators.';
    container.innerHTML = '<p style="color:#888;font-size:14px;padding:20px 0">' + msg + '</p>';
    return;
  }
  container.innerHTML = data.map(account => {
    const posts = account.posts.map(p => {
      const views    = p.video_views ? '👁 ' + fmtNum(p.video_views) : '';
      const likes    = p.likes    ? '❤️ ' + fmtNum(p.likes)    : '';
      const comments = p.comments ? '💬 ' + fmtNum(p.comments) : '';
      const date = p.post_timestamp ? new Date(p.post_timestamp).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric'}) : '';
      const metrics = [views, likes, comments].filter(Boolean).join('  ·  ');
      var cap = p.caption ? p.caption.substring(0, 80) : 'View post';
      return '<a href="' + p.url + '" target="_blank" style="display:flex;align-items:center;justify-content:space-between;padding:10px 14px;border-radius:8px;text-decoration:none;color:#111;background:#fff;border:1px solid #eee;">' +
        '<span style="font-size:13px;color:#555;flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-right:16px">' + cap + '</span>' +
        '<span style="font-size:12px;color:#888;white-space:nowrap;margin-right:16px">' + metrics + '</span>' +
        '<span style="font-size:11px;color:#bbb;white-space:nowrap">' + date + '</span>' +
        '</a>';
    }).join('');
    return '<div style="margin-bottom:28px">' +
      '<div style="display:flex;align-items:center;gap:10px;margin-bottom:8px;padding-bottom:8px;border-bottom:1px solid #eee">' +
      '<a href="' + account.profile_url + '" target="_blank" style="font-size:15px;font-weight:700;color:#111;text-decoration:none">' + (account.full_name || account.username) + '</a>' +
      '<span style="font-size:12px;color:#aaa">@' + account.username + '</span>' +
      '<span style="font-size:12px;color:#aaa">' + fmtNum(account.followers) + ' followers</span>' +
      '<span style="font-size:12px;color:#f59e0b">★ ' + account.avg_rating + '</span>' +
      '</div>' +
      '<div style="display:flex;flex-direction:column;gap:6px">' + posts + '</div>' +
      '</div>';
  }).join('');
}

function fmtNum(n) {
  if (!n || n === 0) return '0';
  if (n >= 1000000) return (n/1000000).toFixed(1) + 'M';
  if (n >= 1000) return (n/1000).toFixed(1) + 'K';
  return String(n);
}

async function fetchPosts() {
  const btn = document.getElementById('fetch-posts-btn');
  const progress = document.getElementById('analysis-progress');
  const stage = document.getElementById('analysis-stage');
  const errBanner = document.getElementById('analysis-error');
  if (!btn) return;
  errBanner.style.display = 'none';
  btn.disabled = true; btn.textContent = '⏳ Starting…';
  progress.style.display = 'block';
  stage.style.color = '#888';
  stage.textContent = 'Connecting…';
  try {
    const res = await fetch('/api/analysis/fetch', {method:'POST'});
    const data = await res.json();
    if (data.ok) {
      pollAnalysisStatus();
    } else {
      btn.disabled = false; btn.textContent = '🔄 Fetch Latest Content';
      progress.style.display = 'none';
      errBanner.textContent = '❌ ' + (data.error || 'Could not start');
      errBanner.style.display = 'block';
    }
  } catch(e) {
    btn.disabled = false; btn.textContent = '🔄 Fetch Latest Content';
    progress.style.display = 'none';
    errBanner.textContent = '❌ Network error: ' + e.message;
    errBanner.style.display = 'block';
  }
}

function pollAnalysisStatus() {
  if (analysisPollTimer) clearInterval(analysisPollTimer);
  analysisPollTimer = setInterval(async () => {
    const s = await (await fetch('/api/analysis/status')).json();
    document.getElementById('analysis-bar').style.width = s.pct + '%';
    document.getElementById('analysis-stage').textContent = s.stage || 'Running…';
    if (!s.running) {
      clearInterval(analysisPollTimer);
      analysisPollTimer = null;
      const btn = document.getElementById('fetch-posts-btn');
      btn.disabled = false; btn.textContent = '🔄 Fetch Latest Content';
      if (!s.error) {
        document.getElementById('analysis-stage').textContent = s.stage;
        document.getElementById('analysis-stage').style.color = '#16a34a';
        loadAnalysis();
        setTimeout(() => { document.getElementById('analysis-progress').style.display='none'; }, 4000);
      }
      else {
        document.getElementById('analysis-progress').style.display='none';
        const eb = document.getElementById('analysis-error');
        eb.textContent = '❌ ' + s.error;
        eb.style.display = 'block';
      }
    }
  }, 2000);
}

// ── Init ───────────────────────────────────────────────────
const initTab = '{{ tab }}';
showTab(initTab);
loadProspects();
if (initTab !== 'pipeline') loadPipe().then(() => { if (reviewedData.length) renderTable(); });
</script>
</body></html>"""


# ── Bootstrap ──────────────────────────────────────────────────────────────────

# Always initialize the DB — runs under both gunicorn and direct python
init_db()

if __name__ == "__main__":
    import webbrowser
    init_db()
    print("\\n🎯 Gravel Prospect App")

    # Check if any users exist
    db = sqlite3.connect(DB_PATH)
    count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    prospect_count = db.execute("SELECT COUNT(*) FROM prospects").fetchone()[0]
    db.close()

    if count == 0:
        print("No users found — opening registration page.")
        print("Run  python3 -B migrate.py  after logging in to import your data.")
    else:
        print(f"Users: {count}  |  Prospects: {prospect_count}")

    port = int(os.environ.get("PORT", 5001))
    print(f"Opening at http://localhost:{port}")
    print("Press Ctrl+C to stop\\n")
    if port == 5001:
        webbrowser.open(f"http://localhost:{port}")
    app.run(debug=False, host="0.0.0.0", port=port)
