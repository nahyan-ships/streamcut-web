"""User accounts, plans and credits (SQLite, one file under DATA_DIR).

Each browser gets an anonymous account on its first visit (signed cookie, see accounts.py). Adding an email links
Whop purchases to it: the Whop webhook finds the account by email or Whop user id and changes its plan, credits
or unlocked premade packs. Set DATA_DIR to a persistent volume or the database is lost on redeploy.
"""

import json
import os
import re
import secrets
import sqlite3
from threading import Lock
import time

from app import jobs

DB_PATH = jobs.DATA_DIR / "streamcut.db"
_lock = Lock()


def _int_env(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


FREE_CREDITS = _int_env("FREE_CREDITS", 5)  # one clip costs one credit

# Limits per plan. Monthly credits are added when a membership starts and on each renewal payment.
PLANS = {
    "free": {"label": "Free", "monthly_credits": 0, "max_clips_per_job": 3, "max_video_minutes": 30, "live": False},
    "pro": {"label": "Pro", "monthly_credits": _int_env("PRO_MONTHLY_CREDITS", 100), "max_clips_per_job": 20,
            "max_video_minutes": 240, "live": True},
    "agency": {"label": "Agency", "monthly_credits": _int_env("AGENCY_MONTHLY_CREDITS", 500), "max_clips_per_job": 60,
               "max_video_minutes": 240, "live": True},
}
EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,24}$")


def _connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA journal_mode=WAL")
    return connection


def init():
    with _lock, _connect() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS users (
            id TEXT PRIMARY KEY, email TEXT UNIQUE, whop_user_id TEXT, plan TEXT NOT NULL DEFAULT 'free',
            plan_status TEXT NOT NULL DEFAULT 'none', plan_ref TEXT, credits INTEGER NOT NULL DEFAULT 0,
            packs TEXT NOT NULL DEFAULT '[]', claimed INTEGER NOT NULL DEFAULT 1, created_at REAL, updated_at REAL)""")
        c.execute("CREATE TABLE IF NOT EXISTS webhook_events (id TEXT PRIMARY KEY, type TEXT, received_at REAL)")


def _user(row):
    if row is None:
        return None
    user = dict(row)
    user["packs"] = json.loads(user["packs"] or "[]")
    return user


def normalize_email(value):
    email = (value or "").strip().lower()
    return email if EMAIL.fullmatch(email) else None


def get_user(user_id):
    with _connect() as c:
        return _user(c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())


def new_user():
    user_id, now = secrets.token_hex(16), time.time()
    with _lock, _connect() as c:
        c.execute("INSERT INTO users (id, credits, claimed, created_at, updated_at) VALUES (?,?,?,?,?)",
                  (user_id, FREE_CREDITS, 1, now, now))
    return get_user(user_id)


def find_for_event(email, whop_user_id):
    with _connect() as c:
        row = None
        if whop_user_id:
            row = c.execute("SELECT * FROM users WHERE whop_user_id=?", (whop_user_id,)).fetchone()
        if row is None and email:
            row = c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone()
        return _user(row)


def ensure_for_event(email, whop_user_id):
    """The account a Whop event belongs to. A buyer who has not added their email in the app yet gets an
    unclaimed account that merges into theirs when they add the same email."""
    user = find_for_event(email, whop_user_id)
    if user or not (email or whop_user_id):
        return user
    user_id, now = secrets.token_hex(16), time.time()
    with _lock, _connect() as c:
        c.execute("INSERT OR IGNORE INTO users (id, email, whop_user_id, credits, claimed, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
                  (user_id, email, whop_user_id, 0, 0, now, now))
    return find_for_event(email, whop_user_id)


def claim_email(user_id, raw_email):
    """Attach an email to this account, or switch to the existing account using that email. Returns (user, error)."""
    email = normalize_email(raw_email)
    if not email:
        return None, "Enter a valid email address."
    with _lock, _connect() as c:
        me = _user(c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())
        if me is None:
            return None, "Account not found."
        if me["email"] == email:
            return me, None
        if me["email"] and (me["plan"] != "free" or me["packs"]):
            return None, "This account already has purchases, so its email can't be changed."
        other = _user(c.execute("SELECT * FROM users WHERE email=?", (email,)).fetchone())
        now = time.time()
        if other:
            if other["claimed"]:
                if me["id"] != other["id"] and me["plan"] == "free" and not me["packs"]:
                    c.execute("DELETE FROM users WHERE id=?", (me["id"],))
                c.execute("UPDATE users SET claimed=1, updated_at=? WHERE id=?", (now, other["id"]))
                return _user(c.execute("SELECT * FROM users WHERE id=?", (other["id"],)).fetchone()), None

            packs = sorted(set(me["packs"]) | set(other["packs"]))
            plan, status, ref = (
                (other["plan"], other["plan_status"], other["plan_ref"])
                if other["plan"] != "free"
                else (me["plan"], me["plan_status"], me["plan_ref"])
            )
            c.execute("DELETE FROM users WHERE id=?", (other["id"],))
            c.execute(
                "UPDATE users SET email=?, whop_user_id=COALESCE(?, whop_user_id), plan=?, plan_status=?, plan_ref=?, "
                "credits=credits+?, packs=?, claimed=1, updated_at=? WHERE id=?",
                (email, other["whop_user_id"], plan, status, ref, other["credits"], json.dumps(packs), now, user_id),
            )
        else:
            c.execute("UPDATE users SET email=?, claimed=1, updated_at=? WHERE id=?", (email, now, user_id))
        return _user(c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()), None


def record_event(key, kind):
    """True the first time a webhook id (or payment id) is seen, so a retry never applies twice."""
    with _lock, _connect() as c:
        try:
            c.execute("INSERT INTO webhook_events (id, type, received_at) VALUES (?,?,?)", (key, kind, time.time()))
            c.execute("DELETE FROM webhook_events WHERE received_at < ?", (time.time() - 90 * 86400,))
            return True
        except sqlite3.IntegrityError:
            return False


def set_whop_user(user_id, whop_user_id):
    if whop_user_id:
        with _lock, _connect() as c:
            c.execute("UPDATE users SET whop_user_id=?, updated_at=? WHERE id=? AND whop_user_id IS NULL",
                      (whop_user_id, time.time(), user_id))


def set_plan(user_id, plan, status, ref=None):
    with _lock, _connect() as c:
        c.execute("UPDATE users SET plan=?, plan_status=?, plan_ref=?, updated_at=? WHERE id=?",
                  (plan, status, ref, time.time(), user_id))


def add_credits(user_id, amount):
    with _lock, _connect() as c:
        c.execute("UPDATE users SET credits=credits+?, updated_at=? WHERE id=?", (int(amount), time.time(), user_id))


def consume_credit(user_id):
    """Spend one credit. False when none are left (atomic, so concurrent jobs cannot overspend)."""
    with _lock, _connect() as c:
        return c.execute("UPDATE users SET credits=credits-1, updated_at=? WHERE id=? AND credits>0",
                         (time.time(), user_id)).rowcount == 1


def credits_left(user_id):
    user = get_user(user_id)
    return user["credits"] if user else 0


def grant_pack(user_id, tier):
    with _lock, _connect() as c:
        row = c.execute("SELECT packs FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            return
        packs = sorted(set(json.loads(row["packs"] or "[]")) | {tier})
        c.execute("UPDATE users SET packs=?, updated_at=? WHERE id=?", (json.dumps(packs), time.time(), user_id))


def paid_plan_count():
    with _connect() as c:
        return c.execute("SELECT COUNT(*) FROM users WHERE plan!='free' AND plan_status='active'").fetchone()[0]


def forget_event(*keys):
    with _lock, _connect() as c:
        for key in keys:
            c.execute("DELETE FROM webhook_events WHERE id=?", (key,))