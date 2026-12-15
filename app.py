"""
NEXORA PULSE — your digital universe.

A WhatsApp-Desktop-style messenger built with Streamlit + SQLite, with
embedded VDO.Ninja video calls.

Run:  streamlit run app.py
The SQLite database (nexora_chat.db) and all tables are created automatically.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import re
import secrets
import sqlite3
import string
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import streamlit as st

# ─────────────────────────────────────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────────────────────────────────────
APP_NAME = "Nexora Pulse"
DB_PATH = Path(__file__).resolve().parent / "nexora_chat.db"
TS_FMT = "%Y-%m-%d %H:%M:%S"

PBKDF2_ITERATIONS = 260_000
USERNAME_RE = re.compile(r"^[a-z0-9_]{3,20}$")
PULSE_RE = re.compile(r"^PULSE-[A-Z]{2}[0-9]{3}-[A-Z]{2}[0-9]{3}$")
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 128
MAX_DISPLAY_NAME = 40
MAX_MESSAGE_LEN = 1_000_000  # supports very long pasted messages

MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # 20 MB per attachment
PAGE_SIZE = 150                 # messages loaded per conversation view
CHAT_REFRESH_SECONDS = 2        # live message refresh
SIDEBAR_REFRESH_SECONDS = 3     # contact list / previews / unread refresh
ONLINE_WINDOW_SECONDS = 30      # seen within this window == "online"
PRESENCE_THROTTLE_SECONDS = 8
CALL_TTL = timedelta(hours=3)   # a "call in progress" marker expires after this

MAX_LOGIN_FAILS = 5
LOGIN_LOCK_SECONDS = 30

VDO_BASE = "https://vdo.ninja/"

AVATAR_GRADIENTS = [
    ("#4285FF", "#8B5CF6"),
    ("#3B6FE0", "#A855F7"),
    ("#5B8CFF", "#7C3AED"),
    ("#2F7BFF", "#9F6BFF"),
    ("#6A7BFF", "#8B5CF6"),
    ("#4A90FF", "#B06BFF"),
]

# ─────────────────────────────────────────────────────────────────────────────
# Time helpers (everything is stored in UTC, shown in the browser's timezone)
# ─────────────────────────────────────────────────────────────────────────────

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ts(dt: datetime | None = None) -> str:
    return (dt or utcnow()).strftime(TS_FMT)


def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, TS_FMT).replace(tzinfo=timezone.utc)


def tz_offset_minutes() -> int:
    """Browser offset in minutes (JavaScript convention: UTC+5:30 -> -330)."""
    try:
        value = st.context.timezone_offset
        return int(value) if value is not None else 0
    except Exception:
        return 0


def to_local(dt: datetime, offset: int) -> datetime:
    return dt - timedelta(minutes=offset)


def fmt_clock(dt: datetime) -> str:
    return dt.strftime("%I:%M %p").lstrip("0")


def day_label(day, today) -> str:
    if day == today:
        return "Today"
    if day == today - timedelta(days=1):
        return "Yesterday"
    return day.strftime("%b %d, %Y").replace(" 0", " ")


def last_seen_text(value: str | None, offset: int) -> str:
    if not value:
        return "offline"
    seen = parse_ts(value)
    if (utcnow() - seen).total_seconds() <= ONLINE_WINDOW_SECONDS:
        return "online"
    local = to_local(seen, offset)
    today = to_local(utcnow(), offset).date()
    if local.date() == today:
        return f"last seen today at {fmt_clock(local)}"
    if local.date() == today - timedelta(days=1):
        return f"last seen yesterday at {fmt_clock(local)}"
    return f"last seen {day_label(local.date(), today)}"


def is_online(value: str | None) -> bool:
    if not value:
        return False
    return (utcnow() - parse_ts(value)).total_seconds() <= ONLINE_WINDOW_SECONDS


# ─────────────────────────────────────────────────────────────────────────────
# Database — SQLite, created and migrated automatically
# ─────────────────────────────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name  TEXT NOT NULL,
    pulse_id      TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    last_seen     TEXT
);

CREATE TABLE IF NOT EXISTS user_settings (
    user_id          INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    profile_picture  BLOB,
    profile_mime     TEXT,
    sound_enabled    INTEGER NOT NULL DEFAULT 1,
    sound_style      TEXT NOT NULL DEFAULT 'classic'
);

CREATE TABLE IF NOT EXISTS friend_requests (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    sender_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    receiver_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'accepted', 'declined')),
    created_at   TEXT NOT NULL,
    responded_at TEXT,
    CHECK (sender_id <> receiver_id),
    UNIQUE (sender_id, receiver_id)
);

CREATE TABLE IF NOT EXISTS friendships (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_a_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    user_b_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    CHECK (user_a_id < user_b_id),
    UNIQUE (user_a_id, user_b_id)
);

CREATE TABLE IF NOT EXISTS conversations (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_a_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    user_b_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    vdo_room        TEXT NOT NULL UNIQUE,
    vdo_password    TEXT NOT NULL,
    call_started_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    call_started_at TEXT,
    created_at      TEXT NOT NULL,
    CHECK (user_a_id < user_b_id),
    UNIQUE (user_a_id, user_b_id)
);

CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    sender_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    body            TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 1000000),
    created_at      TEXT NOT NULL,
    read_at         TEXT
);

CREATE TABLE IF NOT EXISTS message_attachments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id  INTEGER NOT NULL UNIQUE REFERENCES messages(id) ON DELETE CASCADE,
    file_name   TEXT NOT NULL,
    mime_type   TEXT NOT NULL,
    file_data   BLOB NOT NULL,
    file_size   INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_conv      ON messages (conversation_id, id);
CREATE INDEX IF NOT EXISTS idx_requests_receiver  ON friend_requests (receiver_id, status);
CREATE INDEX IF NOT EXISTS idx_requests_sender    ON friend_requests (sender_id, status);
"""


@contextmanager
def db(write: bool = False):
    """Open a short-lived SQLite connection.

    write=True wraps the block in a BEGIN IMMEDIATE transaction that is
    committed on success and rolled back on any error. The connection is
    always closed.
    """
    conn = sqlite3.connect(str(DB_PATH), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if write:
            conn.execute("COMMIT")
    except BaseException:
        if write:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    finally:
        conn.close()


def init_schema() -> None:
    """Create nexora_chat.db and every table (idempotent)."""
    conn = sqlite3.connect(str(DB_PATH), timeout=15)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)
        # Idempotent settings migration for databases created by older app versions.
        conn.execute("""CREATE TABLE IF NOT EXISTS user_settings (
            user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            profile_picture BLOB, profile_mime TEXT,
            sound_enabled INTEGER NOT NULL DEFAULT 1,
            sound_style TEXT NOT NULL DEFAULT 'classic'
        )""")
        # Upgrade older databases whose messages were limited to 2,000 chars.
        sql_row = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='messages'"
        ).fetchone()
        table_sql = (sql_row[0] or "") if sql_row else ""
        if "BETWEEN 1 AND 2000" in table_sql:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("""
                CREATE TABLE messages_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id INTEGER NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                    sender_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    body TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 1000000),
                    created_at TEXT NOT NULL,
                    read_at TEXT
                )
            """)
            conn.execute("""
                INSERT INTO messages_new (id, conversation_id, sender_id, body, created_at, read_at)
                SELECT id, conversation_id, sender_id, body, created_at, read_at FROM messages
            """)
            conn.execute("DROP TABLE messages")
            conn.execute("ALTER TABLE messages_new RENAME TO messages")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_messages_conv ON messages (conversation_id, id)")
            conn.commit()
            conn.execute("PRAGMA foreign_keys = ON")
        conn.commit()
    finally:
        conn.close()


@st.cache_resource(show_spinner=False)
def _init_once(path: str) -> bool:
    init_schema()
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Security helpers
# ─────────────────────────────────────────────────────────────────────────────

def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt_hex, digest_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
        return hmac.compare_digest(digest.hex(), digest_hex)
    except (ValueError, TypeError):
        return False


_DUMMY_HASH = hash_password("nexora-dummy-password")  # equalises timing for unknown users

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_display_name(value: str) -> str:
    value = _CONTROL_RE.sub("", value or "")
    return re.sub(r"\s+", " ", value).strip()


def clean_message(value: str) -> str:
    value = _CONTROL_RE.sub("", value or "").replace("\r\n", "\n").replace("\r", "\n")
    return value.strip()


def generate_pulse_id() -> str:
    def part() -> str:
        letters = "".join(secrets.choice(string.ascii_uppercase) for _ in range(2))
        digits = "".join(secrets.choice(string.digits) for _ in range(3))
        return letters + digits

    return f"PULSE-{part()}-{part()}"


def normalize_pulse(value: str) -> str:
    return re.sub(r"\s+", "", (value or "")).upper()


# ─────────────────────────────────────────────────────────────────────────────
# Accounts
# ─────────────────────────────────────────────────────────────────────────────
USER_COLUMNS = "id, username, display_name, pulse_id, last_seen"


def register_user(username: str, display_name: str, password: str, confirm: str):
    """Returns (ok, message, user_id)."""
    uname = (username or "").strip().lower()
    dname = clean_display_name(display_name)
    if not USERNAME_RE.match(uname):
        return False, "Username must be 3–20 characters: letters, numbers or underscores.", None
    if not dname or len(dname) > MAX_DISPLAY_NAME:
        return False, f"Display name must be 1–{MAX_DISPLAY_NAME} characters.", None
    if len(password or "") < MIN_PASSWORD_LEN:
        return False, f"Password must be at least {MIN_PASSWORD_LEN} characters.", None
    if len(password) > MAX_PASSWORD_LEN:
        return False, f"Password must be at most {MAX_PASSWORD_LEN} characters.", None
    if password != confirm:
        return False, "The two passwords do not match.", None

    pw_hash = hash_password(password)
    for _ in range(25):
        pulse = generate_pulse_id()
        try:
            with db(write=True) as c:
                cur = c.execute(
                    "INSERT INTO users (username, display_name, pulse_id, password_hash, created_at, last_seen) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (uname, dname, pulse, pw_hash, ts(), ts()),
                )
                return True, "Account created.", cur.lastrowid
        except sqlite3.IntegrityError as exc:
            if "users.username" in str(exc):
                return False, "That username is already taken.", None
            continue  # Pulse ID collision: draw another one
    return False, "Could not allocate a Pulse ID. Please try again.", None


def authenticate(username: str, password: str):
    uname = (username or "").strip().lower()
    with db() as c:
        row = c.execute(
            "SELECT id, password_hash FROM users WHERE username = ?", (uname,)
        ).fetchone()
    if row is None:
        verify_password(password or "", _DUMMY_HASH)
        return None
    if not verify_password(password or "", row["password_hash"]):
        return None
    return row["id"]


def get_user(user_id: int | None):
    if user_id is None:
        return None
    with db() as c:
        row = c.execute(
            f"SELECT {USER_COLUMNS}, s.profile_picture, s.profile_mime, "
            "COALESCE(s.sound_enabled, 1) AS sound_enabled, "
            "COALESCE(s.sound_style, 'classic') AS sound_style "
            "FROM users u LEFT JOIN user_settings s ON s.user_id=u.id WHERE u.id = ?",
            (user_id,),
        ).fetchone()
    return dict(row) if row else None


def save_user_settings(user_id: int, sound_enabled: bool, sound_style: str,
                       profile_picture: bytes | None = None, profile_mime: str | None = None,
                       update_picture: bool = False) -> None:
    sound_style = sound_style if sound_style in {"classic", "soft", "chime"} else "classic"
    with db(write=True) as c:
        c.execute(
            "INSERT INTO user_settings (user_id, sound_enabled, sound_style) VALUES (?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET sound_enabled=excluded.sound_enabled, sound_style=excluded.sound_style",
            (user_id, int(bool(sound_enabled)), sound_style),
        )
        if update_picture:
            c.execute(
                "UPDATE user_settings SET profile_picture=?, profile_mime=? WHERE user_id=?",
                (profile_picture, profile_mime, user_id),
            )


def find_user_by_pulse(pulse: str):
    with db() as c:
        row = c.execute(
            f"SELECT {USER_COLUMNS} FROM users WHERE pulse_id = ?", (normalize_pulse(pulse),)
        ).fetchone()
    return dict(row) if row else None


def update_display_name(user_id: int, name: str):
    dname = clean_display_name(name)
    if not dname or len(dname) > MAX_DISPLAY_NAME:
        return False, f"Display name must be 1–{MAX_DISPLAY_NAME} characters."
    with db(write=True) as c:
        c.execute("UPDATE users SET display_name = ? WHERE id = ?", (dname, user_id))
    return True, "Display name updated."


def touch_presence(user_id: int, force: bool = False) -> None:
    now = time.monotonic()
    if not force and now - st.session_state.get("_last_touch", 0.0) < PRESENCE_THROTTLE_SECONDS:
        return
    st.session_state["_last_touch"] = now
    with db(write=True) as c:
        c.execute("UPDATE users SET last_seen = ? WHERE id = ?", (ts(), user_id))


# ─────────────────────────────────────────────────────────────────────────────
# Contacts: friend requests and friendships
# ─────────────────────────────────────────────────────────────────────────────

def _pair(a: int, b: int):
    return (a, b) if a < b else (b, a)


def _are_friends(c: sqlite3.Connection, a: int, b: int) -> bool:
    lo, hi = _pair(a, b)
    return c.execute(
        "SELECT 1 FROM friendships WHERE user_a_id = ? AND user_b_id = ?", (lo, hi)
    ).fetchone() is not None


def _make_friends(c: sqlite3.Connection, a: int, b: int) -> None:
    lo, hi = _pair(a, b)
    now = ts()
    c.execute(
        "INSERT OR IGNORE INTO friendships (user_a_id, user_b_id, created_at) VALUES (?, ?, ?)",
        (lo, hi, now),
    )
    c.execute(
        "INSERT OR IGNORE INTO conversations (user_a_id, user_b_id, vdo_room, vdo_password, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (lo, hi, "nexora" + secrets.token_hex(8), secrets.token_hex(6), now),
    )


def relation(me: int, other: int) -> str:
    """'self' | 'friends' | 'sent' | 'received' | 'none'"""
    if me == other:
        return "self"
    with db() as c:
        if _are_friends(c, me, other):
            return "friends"
        if c.execute(
            "SELECT 1 FROM friend_requests WHERE sender_id=? AND receiver_id=? AND status='pending'",
            (me, other),
        ).fetchone():
            return "sent"
        if c.execute(
            "SELECT 1 FROM friend_requests WHERE sender_id=? AND receiver_id=? AND status='pending'",
            (other, me),
        ).fetchone():
            return "received"
    return "none"


def send_friend_request(me: int, target: int):
    """Returns (ok, message)."""
    if me == target:
        return False, "That Pulse ID is your own."
    with db(write=True) as c:
        if c.execute("SELECT 1 FROM users WHERE id = ?", (target,)).fetchone() is None:
            return False, "That user no longer exists."
        if _are_friends(c, me, target):
            return False, "You are already contacts."
        incoming = c.execute(
            "SELECT id FROM friend_requests WHERE sender_id=? AND receiver_id=? AND status='pending'",
            (target, me),
        ).fetchone()
        if incoming:  # they already asked us: connect right away
            c.execute(
                "UPDATE friend_requests SET status='accepted', responded_at=? WHERE id=?",
                (ts(), incoming["id"]),
            )
            _make_friends(c, me, target)
            return True, "They had already sent you a request — you are now contacts."
        existing = c.execute(
            "SELECT id, status FROM friend_requests WHERE sender_id=? AND receiver_id=?",
            (me, target),
        ).fetchone()
        if existing and existing["status"] == "pending":
            return False, "Friend request already sent."
        if existing:  # previously declined / accepted-then-removed: ask again
            c.execute(
                "UPDATE friend_requests SET status='pending', created_at=?, responded_at=NULL WHERE id=?",
                (ts(), existing["id"]),
            )
        else:
            c.execute(
                "INSERT INTO friend_requests (sender_id, receiver_id, status, created_at) "
                "VALUES (?, ?, 'pending', ?)",
                (me, target, ts()),
            )
    return True, "Friend request sent."


def respond_to_request(me: int, request_id: int, accept: bool):
    with db(write=True) as c:
        req = c.execute(
            "SELECT id, sender_id FROM friend_requests "
            "WHERE id=? AND receiver_id=? AND status='pending'",
            (request_id, me),
        ).fetchone()
        if req is None:
            return False, "That request is no longer available."
        c.execute(
            "UPDATE friend_requests SET status=?, responded_at=? WHERE id=?",
            ("accepted" if accept else "declined", ts(), request_id),
        )
        if accept:
            _make_friends(c, req["sender_id"], me)
    return True, "Contact added." if accept else "Request declined."


def cancel_request(me: int, request_id: int):
    with db(write=True) as c:
        cur = c.execute(
            "DELETE FROM friend_requests WHERE id=? AND sender_id=? AND status='pending'",
            (request_id, me),
        )
    return (cur.rowcount > 0), "Request cancelled."


def remove_contact(me: int, other: int):
    """Ends the friendship. Chat history is kept and returns if you reconnect."""
    lo, hi = _pair(me, other)
    with db(write=True) as c:
        c.execute("DELETE FROM friendships WHERE user_a_id=? AND user_b_id=?", (lo, hi))
        c.execute(
            "DELETE FROM friend_requests WHERE (sender_id=? AND receiver_id=?) OR (sender_id=? AND receiver_id=?)",
            (me, other, other, me),
        )
        c.execute(
            "UPDATE conversations SET call_started_by=NULL, call_started_at=NULL "
            "WHERE user_a_id=? AND user_b_id=?",
            (lo, hi),
        )
    return True, "Contact removed."


def pending_incoming_count(me: int) -> int:
    with db() as c:
        return c.execute(
            "SELECT COUNT(*) FROM friend_requests WHERE receiver_id=? AND status='pending'", (me,)
        ).fetchone()[0]


def list_requests(me: int):
    with db() as c:
        incoming = c.execute(
            "SELECT r.id, u.id AS user_id, u.display_name, u.username FROM friend_requests r "
            "JOIN users u ON u.id = r.sender_id "
            "WHERE r.receiver_id=? AND r.status='pending' ORDER BY r.id DESC",
            (me,),
        ).fetchall()
        outgoing = c.execute(
            "SELECT r.id, u.id AS user_id, u.display_name, u.username FROM friend_requests r "
            "JOIN users u ON u.id = r.receiver_id "
            "WHERE r.sender_id=? AND r.status='pending' ORDER BY r.id DESC",
            (me,),
        ).fetchall()
    return [dict(r) for r in incoming], [dict(r) for r in outgoing]


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_contacts(me: int, query: str = ""):
    sql = """
    SELECT u.id, u.display_name, u.username, u.last_seen,
           c.id AS conv_id, c.call_started_by, c.call_started_at,
           (SELECT m.body       FROM messages m WHERE m.conversation_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_body,
           (SELECT m.created_at FROM messages m WHERE m.conversation_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_at,
           (SELECT m.sender_id  FROM messages m WHERE m.conversation_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_sender,
           (SELECT m.id         FROM messages m WHERE m.conversation_id = c.id ORDER BY m.id DESC LIMIT 1) AS last_id,
           (SELECT COUNT(*) FROM messages m
             WHERE m.conversation_id = c.id AND m.sender_id <> :me AND m.read_at IS NULL) AS unread
    FROM friendships f
    JOIN users u ON u.id = CASE WHEN f.user_a_id = :me THEN f.user_b_id ELSE f.user_a_id END
    JOIN conversations c ON c.user_a_id = f.user_a_id AND c.user_b_id = f.user_b_id
    WHERE (f.user_a_id = :me OR f.user_b_id = :me)
    """
    params: dict = {"me": me}
    q = (query or "").strip()
    if q:
        sql += " AND (u.display_name LIKE :q ESCAPE '\\' OR u.username LIKE :q ESCAPE '\\')"
        params["q"] = f"%{_like_escape(q)}%"
    with db() as c:
        rows = [dict(r) for r in c.execute(sql, params).fetchall()]
    rows.sort(key=lambda r: (r["last_id"] is None, -(r["last_id"] or 0), r["display_name"].lower()))
    return rows


# ─────────────────────────────────────────────────────────────────────────────
# Conversations and messages
# ─────────────────────────────────────────────────────────────────────────────

def get_conversation(me: int, other: int):
    """The direct conversation between two *accepted friends*, else None."""
    lo, hi = _pair(me, other)
    with db() as c:
        if not _are_friends(c, me, other):
            return None
        row = c.execute(
            "SELECT * FROM conversations WHERE user_a_id=? AND user_b_id=?", (lo, hi)
        ).fetchone()
    return dict(row) if row else None


def send_message(me: int, conv_id: int, body: str):
    """Returns (ok, message). Only friends who belong to the conversation may send."""
    text = clean_message(body)
    if not text:
        return False, "Type a message first."
    if len(text) > MAX_MESSAGE_LEN:
        return False, f"Messages are limited to {MAX_MESSAGE_LEN:,} characters."
    with db(write=True) as c:
        conv = c.execute(
            "SELECT user_a_id, user_b_id FROM conversations WHERE id=?", (conv_id,)
        ).fetchone()
        if conv is None or me not in (conv["user_a_id"], conv["user_b_id"]):
            return False, "Conversation not found."
        other = conv["user_b_id"] if conv["user_a_id"] == me else conv["user_a_id"]
        if not _are_friends(c, me, other):
            return False, "You can only message accepted contacts."
        c.execute(
            "INSERT INTO messages (conversation_id, sender_id, body, created_at) VALUES (?, ?, ?, ?)",
            (conv_id, me, text, ts()),
        )
    return True, "Sent."


def send_attachment(me: int, conv_id: int, file_name: str, mime_type: str, data: bytes):
    """Store an image, audio, or video attachment in SQLite."""
    if not data:
        return False, "The selected file is empty."
    if len(data) > MAX_ATTACHMENT_BYTES:
        return False, "Attachments are limited to 20 MB each."
    allowed = (
        mime_type.startswith("image/")
        or mime_type.startswith("audio/")
        or mime_type.startswith("video/")
    )
    if not allowed:
        return False, "Only image, audio, and video files are supported."
    safe_name = Path(file_name or "attachment").name[:180]
    label = "[Image]" if mime_type.startswith("image/") else (
        "[Audio]" if mime_type.startswith("audio/") else "[Video]"
    )
    with db(write=True) as c:
        conv = c.execute(
            "SELECT user_a_id, user_b_id FROM conversations WHERE id=?", (conv_id,)
        ).fetchone()
        if conv is None or me not in (conv["user_a_id"], conv["user_b_id"]):
            return False, "Conversation not found."
        other = conv["user_b_id"] if conv["user_a_id"] == me else conv["user_a_id"]
        if not _are_friends(c, me, other):
            return False, "You can only message accepted contacts."
        cur = c.execute(
            "INSERT INTO messages (conversation_id, sender_id, body, created_at) VALUES (?, ?, ?, ?)",
            (conv_id, me, label, ts()),
        )
        c.execute(
            "INSERT INTO message_attachments (message_id, file_name, mime_type, file_data, file_size) "
            "VALUES (?, ?, ?, ?, ?)",
            (cur.lastrowid, safe_name, mime_type, sqlite3.Binary(data), len(data)),
        )
    return True, "Attachment sent."


def ensure_attachment_schema() -> None:
    """Create the attachment table even when Streamlit reuses a cached init."""
    with db(write=True) as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS message_attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                message_id INTEGER NOT NULL UNIQUE
                    REFERENCES messages(id) ON DELETE CASCADE,
                file_name TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                file_data BLOB NOT NULL,
                file_size INTEGER NOT NULL
            )
        """)


def fetch_messages(me: int, conv_id: int, limit: int = PAGE_SIZE):
    ensure_attachment_schema()
    """Returns (messages oldest->newest, total_count). Empty for non-participants."""
    with db() as c:
        conv = c.execute(
            "SELECT 1 FROM conversations WHERE id=? AND (user_a_id=? OR user_b_id=?)",
            (conv_id, me, me),
        ).fetchone()
        if conv is None:
            return [], 0
        total = c.execute(
            "SELECT COUNT(*) FROM messages WHERE conversation_id=?", (conv_id,)
        ).fetchone()[0]
        rows = c.execute(
            "SELECT m.id, m.sender_id, m.body, m.created_at, m.read_at, "
            "a.file_name, a.mime_type, a.file_data, a.file_size "
            "FROM (SELECT id, sender_id, body, created_at, read_at FROM messages "
            "WHERE conversation_id=? ORDER BY id DESC LIMIT ?) m "
            "LEFT JOIN message_attachments a ON a.message_id=m.id ORDER BY m.id ASC",
            (conv_id, limit),
        ).fetchall()
    return [dict(r) for r in rows], total


def mark_read(me: int, conv_id: int) -> None:
    with db(write=True) as c:
        c.execute(
            "UPDATE messages SET read_at=? WHERE conversation_id=? AND sender_id<>? AND read_at IS NULL "
            "AND EXISTS (SELECT 1 FROM conversations WHERE id=? AND (user_a_id=? OR user_b_id=?))",
            (ts(), conv_id, me, conv_id, me, me),
        )


# ─────────────────────────────────────────────────────────────────────────────
# Video calls (VDO.Ninja)
# ─────────────────────────────────────────────────────────────────────────────

def vdo_url(conv: dict, display_name: str) -> str:
    """Documented VDO.Ninja URL parameters only: room, password, label.

    The room and password come from the conversation row, so both participants
    always join the same private room.
    """
    return (
        f"{VDO_BASE}?room={conv['vdo_room']}"
        f"&password={conv['vdo_password']}"
        f"&label={quote(display_name, safe='')}"
    )


def start_call(me: int, conv_id: int) -> bool:
    with db(write=True) as c:
        conv = c.execute(
            "SELECT user_a_id, user_b_id FROM conversations WHERE id=?", (conv_id,)
        ).fetchone()
        if conv is None or me not in (conv["user_a_id"], conv["user_b_id"]):
            return False
        other = conv["user_b_id"] if conv["user_a_id"] == me else conv["user_a_id"]
        if not _are_friends(c, me, other):
            return False
        c.execute(
            "UPDATE conversations SET call_started_by=?, call_started_at=? WHERE id=?",
            (me, ts(), conv_id),
        )
    return True


def end_call(me: int, conv_id: int) -> None:
    with db(write=True) as c:
        c.execute(
            "UPDATE conversations SET call_started_by=NULL, call_started_at=NULL "
            "WHERE id=? AND (user_a_id=? OR user_b_id=?)",
            (conv_id, me, me),
        )


def active_call(conv: dict | None):
    """Returns the id of the user who started a still-active call, else None."""
    if not conv or not conv.get("call_started_by") or not conv.get("call_started_at"):
        return None
    if utcnow() - parse_ts(conv["call_started_at"]) > CALL_TTL:
        return None
    return conv["call_started_by"]


# ─────────────────────────────────────────────────────────────────────────────
# Presentation helpers
# ─────────────────────────────────────────────────────────────────────────────

def esc(value) -> str:
    return html.escape(str(value), quote=True)


def initials(name: str) -> str:
    parts = [p for p in re.split(r"\s+", name.strip()) if p]
    if not parts:
        return "?"
    if len(parts) == 1:
        return esc(parts[0][:2].upper())
    return esc((parts[0][0] + parts[-1][0]).upper())


def avatar_html(name: str, uid: int, size: int = 46, online: bool | None = None) -> str:
    g1, g2 = AVATAR_GRADIENTS[uid % len(AVATAR_GRADIENTS)]
    dot = ""
    if online is not None:
        dot = f'<i class="nx-dot {"on" if online else "off"}"></i>'
    return (
        f'<div class="nx-av" style="--sz:{size}px;--g1:{g1};--g2:{g2}">{initials(name)}{dot}</div>'
    )


def profile_avatar_html(user: dict, size: int = 46, online: bool | None = None) -> str:
    picture = user.get("profile_picture")
    mime = user.get("profile_mime") or "image/jpeg"
    if picture:
        encoded = base64.b64encode(picture).decode("ascii")
        dot = f'<i class="nx-dot {"on" if online else "off"}"></i>' if online is not None else ""
        return (f'<div class="nx-av" style="--sz:{size}px;background-image:url(data:{esc(mime)};base64,{encoded});'
                'background-size:cover;background-position:center;color:transparent">'
                f'&nbsp;{dot}</div>')
    return avatar_html(user.get("display_name", "?"), user.get("id", 0), size, online)


def short_preview(text: str, limit: int = 34) -> str:
    one_line = re.sub(r"\s+", " ", text).strip()
    return one_line if len(one_line) <= limit else one_line[: limit - 1].rstrip() + "…"


def list_time_label(value: str | None, offset: int) -> str:
    if not value:
        return ""
    local = to_local(parse_ts(value), offset)
    today = to_local(utcnow(), offset).date()
    if local.date() == today:
        return fmt_clock(local)
    if local.date() == today - timedelta(days=1):
        return "Yesterday"
    return local.strftime("%b %d").replace(" 0", " ")


def highlight(text: str, query: str) -> str:
    """HTML-escape text and wrap case-insensitive query matches in <mark>."""
    if not query:
        return esc(text)
    parts = re.split(f"({re.escape(query)})", text, flags=re.IGNORECASE)
    out = []
    for part in parts:
        if part and part.lower() == query.lower():
            out.append(f"<mark>{esc(part)}</mark>")
        else:
            out.append(esc(part))
    return "".join(out)


def build_chat_html(me: int, messages: list[dict], query: str, offset: int) -> str:
    """Chat window markup. Items are emitted newest-first inside a column-reverse
    flex container, so the view is always pinned to the latest message without
    any JavaScript."""
    q = (query or "").strip()
    today = to_local(utcnow(), offset).date()
    chunks: list[str] = []
    last_day = None
    shown = 0
    for m in messages:
        if q and q.lower() not in m["body"].lower():
            continue
        shown += 1
        local = to_local(parse_ts(m["created_at"]), offset)
        if local.date() != last_day:
            chunks.append(f'<div class="nx-day"><span>{esc(day_label(local.date(), today))}</span></div>')
            last_day = local.date()
        mine = m["sender_id"] == me
        body = highlight(m["body"], q).replace("\n", "<br>")
        media_html = ""
        if m.get("file_data") is not None:
            encoded = base64.b64encode(m["file_data"]).decode("ascii")
            mime = esc(m.get("mime_type") or "application/octet-stream")
            filename = esc(m.get("file_name") or "attachment")
            uri = f"data:{mime};base64,{encoded}"
            if mime.startswith("image/"):
                media_html = f'<img class="nx-media-image" src="{uri}" alt="{filename}">'
            elif mime.startswith("audio/"):
                media_html = f'<audio class="nx-media-player" controls preload="metadata" src="{uri}"></audio>'
            elif mime.startswith("video/"):
                media_html = f'<video class="nx-media-video" controls preload="metadata" src="{uri}"></video>'
            media_html += f'<div class="nx-file-name">{filename} · {m.get("file_size", 0) // 1024} KB</div>'
        tick = ""
        if mine:
            tick = (
                '<span class="nx-tick read" title="Read">✓✓</span>'
                if m["read_at"]
                else '<span class="nx-tick" title="Sent">✓</span>'
            )
        chunks.append(
            f'<div class="nx-row {"out" if mine else "in"}"><div class="nx-bubble">'
            f'<div class="nx-text">{body}</div>{media_html}'
            f'<div class="nx-meta">{esc(fmt_clock(local))}{tick}</div></div></div>'
        )
    if not chunks:
        text = "No messages match your search." if q else "No messages yet. Say hello."
        return f'<div class="nx-chat"><div class="nx-empty">{text}</div></div>'
    chunks.reverse()
    return '<div class="nx-chat">' + "".join(chunks) + "</div>"


# ─────────────────────────────────────────────────────────────────────────────
# Styling
# ─────────────────────────────────────────────────────────────────────────────
CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Sora:wght@400;500;600;700&display=swap');

:root{
  --nx-bg:#090D18; --nx-bg2:#10182A; --nx-blue:#4285FF; --nx-violet:#8B5CF6; --nx-text:#F4F6FF;
  --nx-muted:rgba(244,246,255,.58); --nx-line:rgba(255,255,255,.08);
  --nx-glass:rgba(16,24,42,.66);
  --nx-grad:linear-gradient(135deg,#4285FF 0%,#8B5CF6 100%);
}
html,body,[data-testid="stApp"],button,input,textarea{
  font-family:'Sora','Segoe UI',system-ui,-apple-system,sans-serif !important;
}
[data-testid="stApp"]{
  background:
    radial-gradient(900px 520px at 88% -8%, rgba(139,92,246,.22), transparent 60%),
    radial-gradient(820px 520px at -8% 108%, rgba(66,133,255,.18), transparent 60%),
    #090D18;
  color:var(--nx-text);
}
[data-testid="stHeader"]{background:transparent;}
[data-testid="stToolbar"], footer, #MainMenu{visibility:hidden;}
[data-testid="stMainBlockContainer"], .block-container{
  max-width:1120px; padding:1rem 1.6rem 6.5rem;
}

/* ── Sidebar ───────────────────────────────────────────── */
[data-testid="stSidebar"]{
  background:rgba(12,18,34,.82); backdrop-filter:blur(22px);
  border-right:1px solid var(--nx-line);
}
@media (min-width: 900px){
  [data-testid="stSidebar"]{min-width:350px !important; max-width:350px !important;}
}
[data-testid="stSidebarContent"]{padding-top:.4rem;}
[data-testid="stSidebar"] [data-testid="stVerticalBlock"]{gap:.35rem;}

.nx-brand{display:flex;align-items:center;gap:12px;padding:6px 4px 4px;}
.nx-logo{position:relative;width:36px;height:36px;border-radius:50%;
  background:conic-gradient(from 210deg,#4285FF,#8B5CF6,#4285FF);flex:none;}
.nx-logo::after{content:"";position:absolute;inset:7px;border-radius:50%;background:#0C1222;}
.nx-logo::before{content:"";position:absolute;width:8px;height:8px;border-radius:50%;
  background:#F4F6FF;top:-1px;right:3px;z-index:2;box-shadow:0 0 12px #8B5CF6;}
.nx-wordmark{font-weight:700;font-size:1.1rem;letter-spacing:.12em;line-height:1.1;
  background:var(--nx-grad);-webkit-background-clip:text;background-clip:text;color:transparent;}
.nx-tag{font-size:.72rem;color:var(--nx-muted);margin-top:2px;}

/* avatars */
.nx-av{position:relative;flex:none;width:var(--sz,46px);height:var(--sz,46px);border-radius:50%;
  display:flex;align-items:center;justify-content:center;font-weight:600;
  font-size:calc(var(--sz,46px) * .36);color:#fff;
  background:linear-gradient(135deg,var(--g1),var(--g2));
  box-shadow:0 4px 14px rgba(66,133,255,.25);}
.nx-dot{position:absolute;right:-1px;bottom:-1px;width:12px;height:12px;border-radius:50%;
  border:2px solid #0C1222;background:#5b6478;}
.nx-dot.on{background:#34D399;box-shadow:0 0 8px rgba(52,211,153,.7);}

/* contact rows: HTML card followed by a normal, visible button */
[class*="st-key-contact"]{border-radius:16px;gap:.1rem !important;padding-bottom:6px;
  transition:background .16s ease;}
[class*="st-key-contact"]:hover{background:rgba(255,255,255,.055);}
[class*="st-key-contactsel_"]{
  background:linear-gradient(135deg,rgba(66,133,255,.20),rgba(139,92,246,.20));
  box-shadow:inset 0 0 0 1px rgba(139,92,246,.38);}
[class*="st-key-contact"] .stButton > button{min-height:34px;padding:2px 10px;font-size:.82rem;}
.nx-contact{display:flex;align-items:center;gap:12px;padding:9px 10px;}
.nx-ct{flex:1;min-width:0;}
.nx-ct-top,.nx-ct-bot{display:flex;align-items:center;justify-content:space-between;gap:8px;}
.nx-name{font-weight:600;font-size:.93rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.nx-time{font-size:.7rem;color:var(--nx-muted);flex:none;}
.nx-prev{font-size:.8rem;color:var(--nx-muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.nx-prev.live{color:#34D399;font-weight:500;}
.nx-badge{flex:none;min-width:20px;height:20px;padding:0 6px;border-radius:10px;background:var(--nx-grad);
  font-size:.7rem;font-weight:600;display:flex;align-items:center;justify-content:center;}
.nx-empty-side{padding:22px 10px;text-align:center;color:var(--nx-muted);font-size:.85rem;line-height:1.6;}

/* ── Buttons & inputs ─────────────────────────────────── */
.stButton > button, [data-testid="stFormSubmitButton"] button, [data-testid="stPopover"] > div > button{
  border-radius:12px;border:1px solid var(--nx-line);background:rgba(255,255,255,.05);
  color:var(--nx-text);transition:background .16s ease, border-color .16s ease, transform .16s ease;}
.stButton > button:hover, [data-testid="stFormSubmitButton"] button:hover, [data-testid="stPopover"] > div > button:hover{
  border-color:rgba(139,92,246,.6);background:rgba(139,92,246,.14);color:#fff;transform:translateY(-1px);}
.stButton > button[kind="primary"], [data-testid="stFormSubmitButton"] button[kind="primaryFormSubmit"]{
  background:var(--nx-grad);border:none;color:#fff;font-weight:600;
  box-shadow:0 6px 20px rgba(88,101,255,.35);}
.stButton > button[kind="primary"]:hover, [data-testid="stFormSubmitButton"] button[kind="primaryFormSubmit"]:hover{
  filter:brightness(1.1);background:var(--nx-grad);}
[data-testid="stTextInput"] input{
  border-radius:12px;background:rgba(255,255,255,.05);border:1px solid var(--nx-line);color:var(--nx-text);}
[data-testid="stTextInput"] input:focus{border-color:var(--nx-blue);box-shadow:0 0 0 1px var(--nx-blue);}
[data-testid="stTextInput"] > div > div{border-radius:12px;background:transparent;}
[data-testid="stForm"]{border:1px solid var(--nx-line);border-radius:16px;background:rgba(255,255,255,.025);}
[data-baseweb="tab-list"]{gap:6px;}
[data-baseweb="tab-highlight"]{background:var(--nx-grad) !important;height:3px;border-radius:3px;}

/* ── Chat header ──────────────────────────────────────── */
.st-key-chathead{background:var(--nx-glass);backdrop-filter:blur(18px);
  border:1px solid var(--nx-line);border-radius:18px;padding:.5rem .9rem;margin-bottom:.35rem;}
.nx-head{display:flex;align-items:center;gap:12px;}
.nx-head .nx-name{font-size:1.02rem;}
.nx-status{font-size:.76rem;color:var(--nx-muted);}
.nx-status.on{color:#34D399;}

/* ── Chat window ──────────────────────────────────────── */
.nx-chat{display:flex;flex-direction:column-reverse;gap:6px;overflow-y:auto;
  height:calc(100vh - 245px);min-height:280px;padding:18px 16px;border-radius:20px;
  background:rgba(16,24,42,.5);border:1px solid var(--nx-line);}
.nx-chat > *{flex-shrink:0;}
.nx-row{display:flex;}
.nx-row.out{justify-content:flex-end;}
.nx-bubble{max-width:min(72%,560px);padding:8px 12px 6px;border-radius:16px;word-wrap:break-word;
  overflow-wrap:anywhere;line-height:1.45;font-size:.93rem;}
.nx-row.in .nx-bubble{background:#18223A;border:1px solid var(--nx-line);border-bottom-left-radius:4px;}
.nx-row.out .nx-bubble{background:var(--nx-grad);border-bottom-right-radius:4px;
  box-shadow:0 6px 20px rgba(88,101,255,.28);}
.nx-meta{display:flex;justify-content:flex-end;align-items:center;gap:5px;
  font-size:.66rem;opacity:.72;margin-top:2px;}
.nx-tick{letter-spacing:-2px;}
.nx-tick.read{color:#BFF3FF;opacity:1;}
.nx-text{white-space:normal;overflow-wrap:anywhere;word-break:break-word;}
.nx-media-image,.nx-media-video{display:block;max-width:100%;max-height:360px;border-radius:12px;margin-top:8px;}
.nx-media-player{display:block;width:min(100%,360px);margin-top:8px;}
.nx-file-name{font-size:.7rem;opacity:.75;margin-top:4px;overflow-wrap:anywhere;}
.nx-text mark{background:rgba(255,214,102,.9);color:#10182A;border-radius:4px;padding:0 2px;}
.nx-day{display:flex;justify-content:center;margin:10px 0 4px;}
.nx-day span{font-size:.72rem;padding:4px 12px;border-radius:999px;
  background:rgba(255,255,255,.06);border:1px solid var(--nx-line);color:var(--nx-muted);}
.nx-empty{margin:auto;color:var(--nx-muted);font-size:.9rem;}

/* call banner */
.nx-call{display:flex;align-items:center;gap:10px;padding:10px 14px;border-radius:14px;margin-bottom:6px;
  background:linear-gradient(135deg,rgba(52,211,153,.16),rgba(66,133,255,.16));
  border:1px solid rgba(52,211,153,.4);font-size:.88rem;}

/* ── Composer ─────────────────────────────────────────── */
[data-testid="stBottom"], [data-testid="stBottom"] > div{background:transparent !important;}
[data-testid="stChatInput"]{border-radius:18px;background:var(--nx-glass);backdrop-filter:blur(18px);
  border:1px solid var(--nx-line);}
[data-testid="stChatInput"]:focus-within{border-color:var(--nx-violet);box-shadow:0 0 0 1px var(--nx-violet);}
[data-testid="stChatInput"] textarea{color:var(--nx-text);}
[data-testid="stChatInput"] button{background:var(--nx-grad);color:#fff;border-radius:12px;}

/* ── Auth + empty states ──────────────────────────────── */
.st-key-authcard{background:var(--nx-glass);backdrop-filter:blur(22px);border:1px solid var(--nx-line);
  border-radius:24px;padding:1.4rem 1.5rem 1.2rem;box-shadow:0 30px 80px rgba(0,0,0,.45);}
.nx-hero{text-align:center;padding:2.4rem 0 1.2rem;}
.nx-hero .nx-wordmark{font-size:1.9rem;letter-spacing:.14em;}
.nx-hero .nx-tag{font-size:.95rem;margin-top:8px;}
.nx-welcome{margin:12vh auto 0;max-width:460px;text-align:center;padding:34px 28px;border-radius:24px;
  background:var(--nx-glass);backdrop-filter:blur(18px);border:1px solid var(--nx-line);}
.nx-welcome h3{margin:10px 0 6px;font-weight:600;}
.nx-welcome p{color:var(--nx-muted);font-size:.9rem;line-height:1.6;margin:0;}
.nx-card{display:flex;align-items:center;gap:12px;padding:10px 12px;border-radius:14px;
  background:rgba(255,255,255,.04);border:1px solid var(--nx-line);}
.nx-card .nx-sub{font-size:.76rem;color:var(--nx-muted);}

/* ── Force the dark palette even when Streamlit starts in its light theme ── */
html{color-scheme:dark;}
[data-testid="stApp"], [data-testid="stSidebar"], [data-testid="stSidebarContent"]{color:var(--nx-text);}
.nx-card, .nx-contact, .nx-head, .nx-welcome, .nx-call, .nx-hero{color:var(--nx-text);}
[data-testid="stWidgetLabel"], [data-testid="stWidgetLabel"] p, [data-testid="stCheckbox"] p,
[data-testid="stMarkdownContainer"] p, [data-testid="stMarkdownContainer"] li,
[data-testid="stMarkdownContainer"] strong, [data-testid="stApp"] h1, [data-testid="stApp"] h2,
[data-testid="stApp"] h3, [data-baseweb="tab"] p, [data-baseweb="tab"] button{color:var(--nx-text) !important;}
[data-testid="stCaptionContainer"], [data-testid="stCaptionContainer"] p{color:var(--nx-muted) !important;}
.nx-tag, .nx-sub, .nx-time, .nx-prev, .nx-status{color:var(--nx-muted);}
.nx-status.on, .nx-prev.live{color:#34D399;}
[data-baseweb="input"], [data-baseweb="base-input"]{background:rgba(255,255,255,.05) !important;border-radius:12px;}
[data-testid="stTextInput"] input, [data-testid="stChatInput"] textarea{
  color:var(--nx-text) !important;-webkit-text-fill-color:var(--nx-text);caret-color:var(--nx-text);background:transparent !important;}
[data-testid="stTextInput"] input::placeholder, [data-testid="stChatInput"] textarea::placeholder{
  color:var(--nx-muted) !important;-webkit-text-fill-color:var(--nx-muted);opacity:1;}
[data-testid="stChatInput"] > div, [data-testid="stChatInputContainer"]{background:transparent !important;}
[data-testid="stCode"], [data-testid="stCode"] pre, [data-testid="stCode"] code{
  background:#0C1222 !important;color:var(--nx-text) !important;border-radius:12px;}
[data-testid="stCode"]{border:1px solid var(--nx-line);}
[data-testid="stCode"] button{color:var(--nx-text) !important;}
[data-testid="stPopoverBody"], [data-baseweb="popover"] > div{background:#10182A !important;color:var(--nx-text);
  border:1px solid var(--nx-line);border-radius:16px;}
[data-testid="stAlert"], [data-testid="stAlertContainer"]{background:rgba(255,255,255,.06) !important;
  border:1px solid var(--nx-line);border-radius:12px;color:var(--nx-text);}
[data-testid="stToast"]{background:#10182A !important;color:var(--nx-text) !important;border:1px solid var(--nx-line);}
[data-testid="stHeader"] button, [data-testid="stExpandSidebarButton"], [data-testid="stSidebarCollapseButton"] button{
  color:var(--nx-text) !important;}
[data-testid="stCheckbox"] span[role="checkbox"]{border-color:var(--nx-muted);}
.stButton > button p, [data-testid="stFormSubmitButton"] button p{color:inherit !important;}

@media (max-width: 640px){
  [data-testid="stMainBlockContainer"], .block-container{padding:.8rem .8rem 6rem;}
  .nx-bubble{max-width:86%;}
  .nx-chat{height:calc(100vh - 300px);}
}
@media (prefers-reduced-motion: reduce){
  .stButton > button, [class*="st-key-contact"]{transition:none;}
}
</style>
"""


def inject_css() -> None:
    st.html(CSS)


# ─────────────────────────────────────────────────────────────────────────────
# Session state
# ─────────────────────────────────────────────────────────────────────────────

def init_state() -> None:
    defaults = {
        "user_id": None,
        "active_contact": None,
        "side_view": "chats",
        "in_call": None,
        "add_result": None,
        "login_fails": 0,
        "login_locked_until": 0.0,
    }
    for key, value in defaults.items():
        st.session_state.setdefault(key, value)


def log_in(user_id: int) -> None:
    st.session_state.clear()
    init_state()
    st.session_state.user_id = user_id
    touch_presence(user_id, force=True)


def log_out() -> None:
    uid = st.session_state.get("user_id")
    conv_id = st.session_state.get("in_call")
    if uid and conv_id:
        end_call(uid, conv_id)
    st.session_state.clear()
    init_state()


def switch_contact(me: int, contact_id: int) -> None:
    conv_id = st.session_state.get("in_call")
    if conv_id:
        end_call(me, conv_id)
    st.session_state.in_call = None
    st.session_state.active_contact = contact_id
    st.session_state.side_view = "chats"


# ─────────────────────────────────────────────────────────────────────────────
# Auth screen
# ─────────────────────────────────────────────────────────────────────────────

def render_auth() -> None:
    _, mid, _ = st.columns([1, 1.3, 1])
    with mid:
        st.html(
            '<div class="nx-hero"><div style="display:flex;justify-content:center;margin-bottom:14px">'
            '<div class="nx-logo" style="width:54px;height:54px"></div></div>'
            '<div class="nx-wordmark">NEXORA PULSE</div>'
            '<div class="nx-tag">Your digital universe</div></div>'
        )
        with st.container(key="authcard"):
            tab_login, tab_signup = st.tabs(["Log in", "Sign up"])

            with tab_login:
                with st.form("login_form", clear_on_submit=False):
                    username = st.text_input("Username", key="login_username", max_chars=20)
                    password = st.text_input(
                        "Password", type="password", key="login_password", max_chars=MAX_PASSWORD_LEN
                    )
                    submitted = st.form_submit_button("Log in", type="primary", width="stretch")
                if submitted:
                    now = time.time()
                    if now < st.session_state.login_locked_until:
                        wait = int(st.session_state.login_locked_until - now) + 1
                        st.error(f"Too many attempts. Try again in {wait} seconds.")
                    else:
                        user_id = authenticate(username, password)
                        if user_id is None:
                            st.session_state.login_fails += 1
                            if st.session_state.login_fails >= MAX_LOGIN_FAILS:
                                st.session_state.login_fails = 0
                                st.session_state.login_locked_until = now + LOGIN_LOCK_SECONDS
                            st.error("Wrong username or password.")
                        else:
                            log_in(user_id)
                            st.rerun()

            with tab_signup:
                with st.form("signup_form", clear_on_submit=False):
                    new_user = st.text_input(
                        "Username", key="signup_username", max_chars=20,
                        help="3–20 characters: letters, numbers, underscores.",
                    )
                    new_name = st.text_input("Display name", key="signup_display", max_chars=MAX_DISPLAY_NAME)
                    new_pw = st.text_input(
                        "Password", type="password", key="signup_password", max_chars=MAX_PASSWORD_LEN,
                        help=f"At least {MIN_PASSWORD_LEN} characters.",
                    )
                    new_pw2 = st.text_input(
                        "Confirm password", type="password", key="signup_confirm", max_chars=MAX_PASSWORD_LEN
                    )
                    created = st.form_submit_button("Create account", type="primary", width="stretch")
                if created:
                    ok, message, user_id = register_user(new_user, new_name, new_pw, new_pw2)
                    if ok:
                        log_in(user_id)
                        st.rerun()
                    else:
                        st.error(message)


# ─────────────────────────────────────────────────────────────────────────────
# Sidebar
# ─────────────────────────────────────────────────────────────────────────────

def contact_card_html(c: dict, me: int, offset: int) -> str:
    call_by = active_call({"call_started_by": c["call_started_by"], "call_started_at": c["call_started_at"]})
    if call_by:
        preview = '<span class="nx-prev live">Video call in progress</span>'
    elif c["last_body"] is not None:
        prefix = "You: " if c["last_sender"] == me else ""
        preview = f'<span class="nx-prev">{esc(prefix + short_preview(c["last_body"]))}</span>'
    else:
        preview = '<span class="nx-prev">Say hello</span>'
    badge = f'<span class="nx-badge">{c["unread"]}</span>' if c["unread"] else ""
    return (
        '<div class="nx-contact">'
        + avatar_html(c["display_name"], c["id"], 46, is_online(c["last_seen"]))
        + '<div class="nx-ct"><div class="nx-ct-top">'
        + f'<span class="nx-name">{esc(c["display_name"])}</span>'
        + f'<span class="nx-time">{esc(list_time_label(c["last_at"], offset))}</span></div>'
        + f'<div class="nx-ct-bot">{preview}{badge}</div></div></div>'
    )


def sidebar_chats_body(me: int, query: str) -> None:
    touch_presence(me)
    offset = tz_offset_minutes()
    waiting = pending_incoming_count(me)
    if waiting:
        label = f"{waiting} friend request{'s' if waiting != 1 else ''} waiting"
        if st.button(label, key="sb_waiting_banner", type="primary", width="stretch"):
            st.session_state.side_view = "requests"
            st.rerun()
    contacts = list_contacts(me, query)
    if not contacts:
        text = (
            "No contacts match your search."
            if (query or "").strip()
            else "No contacts yet.<br>Open <b>Add</b> and enter a friend's Pulse ID to start chatting."
        )
        st.html(f'<div class="nx-empty-side">{text}</div>')
        return
    active = st.session_state.get("active_contact")
    for c in contacts:
        prefix = "contactsel_" if c["id"] == active else "contact_"
        with st.container(key=f"{prefix}{c['id']}"):
            st.html(contact_card_html(c, me, offset))
            if st.button("Open chat", key=f"open_{c['id']}", width="stretch",
                         type="primary" if c["id"] == active else "secondary",
                         help=f"Chat with {c['display_name']}"):
                switch_contact(me, c["id"])
                st.rerun()


def sidebar_requests_body(me: int) -> None:
    touch_presence(me)
    incoming, outgoing = list_requests(me)
    if not incoming and not outgoing:
        st.html('<div class="nx-empty-side">No pending friend requests.</div>')
        return
    if incoming:
        st.markdown("**Received**")
        for r in incoming:
            with st.container(key=f"req_in_{r['id']}"):
                st.html(
                    '<div class="nx-card">'
                    + avatar_html(r["display_name"], r["user_id"], 40)
                    + f'<div><div class="nx-name">{esc(r["display_name"])}</div>'
                    + f'<div class="nx-sub">@{esc(r["username"])}</div></div></div>'
                )
                a, b = st.columns(2)
                if a.button("Accept", key=f"accept_{r['id']}", type="primary", width="stretch"):
                    ok, msg = respond_to_request(me, r["id"], True)
                    st.toast(msg)
                    st.rerun()
                if b.button("Decline", key=f"decline_{r['id']}", width="stretch"):
                    ok, msg = respond_to_request(me, r["id"], False)
                    st.toast(msg)
                    st.rerun()
    if outgoing:
        st.markdown("**Sent**")
        for r in outgoing:
            with st.container(key=f"req_out_{r['id']}"):
                st.html(
                    '<div class="nx-card">'
                    + avatar_html(r["display_name"], r["user_id"], 40)
                    + f'<div><div class="nx-name">{esc(r["display_name"])}</div>'
                    + '<div class="nx-sub">Waiting for a reply</div></div></div>'
                )
                if st.button("Cancel request", key=f"cancelreq_{r['id']}", width="stretch"):
                    cancel_request(me, r["id"])
                    st.rerun()


def sidebar_add_body(me: dict) -> None:
    st.markdown("**Your Pulse ID**")
    st.code(me["pulse_id"], language=None)
    st.caption("Share this ID so friends can find you.")
    with st.form("add_contact_form", clear_on_submit=False):
        pulse = st.text_input("Friend's Pulse ID", key="add_pulse_input",
                              placeholder="PULSE-AB123-DG345", max_chars=24)
        searched = st.form_submit_button("Find user", type="primary", width="stretch")
    if searched:
        normalized = normalize_pulse(pulse)
        if not PULSE_RE.match(normalized):
            st.session_state.add_result = {"error": "Pulse IDs look like PULSE-AB123-DG345."}
        else:
            found = find_user_by_pulse(normalized)
            st.session_state.add_result = (
                {"error": "No user has that Pulse ID."} if found is None else {"user": found}
            )
    result = st.session_state.get("add_result")
    if not result:
        return
    if "error" in result:
        st.error(result["error"])
        return
    user = result["user"]
    rel = relation(me["id"], user["id"])
    st.html(
        '<div class="nx-card">'
        + avatar_html(user["display_name"], user["id"], 42)
        + f'<div><div class="nx-name">{esc(user["display_name"])}</div>'
        + f'<div class="nx-sub">@{esc(user["username"])}</div></div></div>'
    )
    if rel == "self":
        st.info("That's you.")
    elif rel == "friends":
        st.success("Already in your contacts.")
        if st.button("Open chat", key=f"add_open_{user['id']}", width="stretch"):
            switch_contact(me["id"], user["id"])
            st.session_state.add_result = None
            st.rerun()
    elif rel == "sent":
        st.info("Friend request pending.")
    elif rel == "received":
        st.info("This person already sent you a request — see Requests.")
    else:
        if st.button("Send friend request", key=f"send_req_{user['id']}", type="primary", width="stretch"):
            ok, msg = send_friend_request(me["id"], user["id"])
            if ok:
                st.session_state.add_result = None
                st.toast(msg)
                st.rerun()
            else:
                st.error(msg)


def render_sidebar(me: dict) -> None:
    with st.sidebar:
        st.html(
            '<div class="nx-brand"><div class="nx-logo"></div><div>'
            '<div class="nx-wordmark">NEXORA PULSE</div><div class="nx-tag">Your digital universe</div></div></div>'
        )
        # profile row
        with st.container(key="profilerow"):
            c1, c2 = st.columns([4, 1.6], vertical_alignment="center")
            with c1:
                st.html(
                    '<div class="nx-card" style="padding:6px 10px">'
                    + profile_avatar_html(me, 36, True)
                    + f'<div style="min-width:0"><div class="nx-name">{esc(me["display_name"])}</div>'
                    + f'<div class="nx-sub">@{esc(me["username"])}</div></div></div>'
                )
            with c2:
                if st.button("Log out", key="logout_btn", width="stretch"):
                    log_out()
                    st.rerun()

        waiting = pending_incoming_count(me["id"])
        view = st.session_state.side_view
        n1, n2, n3 = st.columns(3)
        if n1.button("Chats", key="nav_chats", type="primary" if view == "chats" else "secondary", width="stretch"):
            st.session_state.side_view = "chats"
            st.rerun()
        if n2.button("Add", key="nav_add", type="primary" if view == "add" else "secondary", width="stretch"):
            st.session_state.side_view = "add"
            st.rerun()
        req_label = f"Requests ({waiting})" if waiting else "Requests"
        if n3.button(req_label, key="nav_requests", type="primary" if view == "requests" else "secondary",
                     width="stretch"):
            st.session_state.side_view = "requests"
            st.rerun()
        if st.button("⚙️ Settings", key="nav_settings", type="primary" if view == "settings" else "secondary", width="stretch"):
            st.session_state.side_view = "settings"
            st.rerun()

        if view == "chats":
            query = st.text_input("Search contacts", key="contact_search",
                                  placeholder="Search contacts", label_visibility="collapsed")
            st.fragment(sidebar_chats_body, run_every=SIDEBAR_REFRESH_SECONDS)(me["id"], query)
        elif view == "requests":
            st.fragment(sidebar_requests_body, run_every=SIDEBAR_REFRESH_SECONDS)(me["id"])
        elif view == "settings":
            st.caption("Settings are available in the main panel.")
        else:
            sidebar_add_body(me)


# ─────────────────────────────────────────────────────────────────────────────
# Main area
# ─────────────────────────────────────────────────────────────────────────────

def render_welcome(me: dict) -> None:
    st.html(
        '<div class="nx-welcome"><div style="display:flex;justify-content:center">'
        '<div class="nx-logo" style="width:56px;height:56px"></div></div>'
        "<h3>Welcome to Nexora Pulse</h3>"
        "<p>Choose a conversation on the left, or open <b>Add</b> and enter a friend's Pulse ID "
        "to connect. Your own Pulse ID:</p></div>"
    )
    _, mid, _ = st.columns([1, 1.2, 1])
    with mid:
        st.code(me["pulse_id"], language=None)


def head_identity(contact_id: int) -> None:
    contact = get_user(contact_id)
    if contact is None:
        return
    status = last_seen_text(contact["last_seen"], tz_offset_minutes())
    on = " on" if status == "online" else ""
    st.html(
        '<div class="nx-head">'
        + avatar_html(contact["display_name"], contact["id"], 44, status == "online")
        + f'<div><div class="nx-name">{esc(contact["display_name"])}</div>'
        + f'<div class="nx-status{on}">{esc(status)}</div></div></div>'
    )


def render_chat_header(me: dict, contact: dict, conv: dict) -> None:
    in_call = st.session_state.get("in_call") == conv["id"]
    with st.container(key="chathead"):
        c1, c2, c3, c4 = st.columns([5, 1.7, 1.45, 1.45], vertical_alignment="center", gap="small")
        with c1:
            st.fragment(head_identity, run_every=6)(contact["id"])
        with c2:
            if st.button("Video call", key=f"videocall_{conv['id']}", icon=":material/videocam:",
                         type="primary", width="stretch", disabled=in_call):
                if start_call(me["id"], conv["id"]):
                    st.session_state.in_call = conv["id"]
                    st.rerun()
                else:
                    st.error("Calls are only available between contacts.")
        with c3:
            with st.popover("Search", icon=":material/search:", width="stretch"):
                st.text_input("Search in this conversation", key=f"msg_search_{conv['id']}",
                              placeholder="Type to filter messages")
                st.caption("Press Enter to apply. Clear the box to see everything.")
        with c4:
            with st.popover("More", icon=":material/more_horiz:", width="stretch"):
                st.markdown(f"**{contact['display_name']}**")
                st.caption(f"@{contact['username']}")
                st.divider()
                st.markdown("**Your profile**")
                with st.form(f"rename_form_{conv['id']}", border=False):
                    new_name = st.text_input("Display name", value=me["display_name"],
                                             key=f"rename_input_{conv['id']}", max_chars=MAX_DISPLAY_NAME)
                    if st.form_submit_button("Save name", width="stretch"):
                        ok, msg = update_display_name(me["id"], new_name)
                        (st.toast if ok else st.error)(msg)
                        if ok:
                            st.rerun()
                st.caption("Your Pulse ID")
                st.code(me["pulse_id"], language=None)
                st.divider()
                sure = st.checkbox(f"Remove {contact['display_name']} from my contacts",
                                   key=f"remove_confirm_{conv['id']}")
                if st.button("Remove contact", key=f"remove_btn_{conv['id']}", disabled=not sure, width="stretch"):
                    if st.session_state.get("in_call") == conv["id"]:
                        end_call(me["id"], conv["id"])
                    remove_contact(me["id"], contact["id"])
                    st.session_state.active_contact = None
                    st.session_state.in_call = None
                    st.toast("Contact removed.")
                    st.rerun()


def chat_body(me_id: int, conv_id: int, contact_id: int, query: str) -> None:
    """Auto-refreshing message list (runs as a Streamlit fragment)."""
    touch_presence(me_id)
    conv = get_conversation(me_id, contact_id)
    if conv is None or conv["id"] != conv_id:  # friendship ended in the meantime
        st.session_state.active_contact = None
        st.session_state.in_call = None
        st.rerun()
    limit = st.session_state.get(f"msg_limit_{conv_id}", PAGE_SIZE)
    messages, total = fetch_messages(me_id, conv_id, limit)
    if any(m["sender_id"] != me_id and m["read_at"] is None for m in messages):
        mark_read(me_id, conv_id)
        for m in messages:  # show them as read right away
            if m["sender_id"] != me_id:
                m["read_at"] = m["read_at"] or ts()

    caller = active_call(conv)
    if caller and caller != me_id:
        st.html('<div class="nx-call">📹 <b>Video call in progress.</b> Your contact is waiting for you.</div>')
        if st.button("Join video call", key=f"join_{conv_id}", type="primary"):
            st.session_state.in_call = conv_id
            st.rerun()
    elif caller == me_id:
        st.html('<div class="nx-call">📹 You started a video call.</div>')
        c1, c2 = st.columns(2)
        if c1.button("Rejoin call", key=f"rejoin_{conv_id}", type="primary", width="stretch"):
            st.session_state.in_call = conv_id
            st.rerun()
        if c2.button("End call", key=f"endidle_{conv_id}", width="stretch"):
            end_call(me_id, conv_id)
            st.rerun()

    if total > len(messages) and not (query or "").strip():
        if st.button(f"Show earlier messages ({total - len(messages)} more)", key=f"more_{conv_id}"):
            st.session_state[f"msg_limit_{conv_id}"] = limit + PAGE_SIZE
            st.rerun(scope="fragment")

    st.html(build_chat_html(me_id, messages, query, tz_offset_minutes()))


def render_call(me: dict, contact: dict, conv: dict) -> None:
    st.html(
        f'<div class="nx-call">📹 In a video call with <b>{esc(contact["display_name"])}</b>. '
        "Allow camera and microphone when your browser asks, then press the Join button inside the call.</div>"
    )
    st.iframe(vdo_url(conv, me["display_name"]), height=620, alt="VDO.Ninja video call")
    st.caption(
        "If the browser blocks the camera or microphone, allow them for this site from the address bar "
        "and press Rejoin. Calls run peer-to-peer through VDO.Ninja; some networks need a TURN relay."
    )
    if st.button("End call", key=f"endcall_{conv['id']}", type="primary", icon=":material/call_end:"):
        end_call(me["id"], conv["id"])
        st.session_state.in_call = None
        st.rerun()


def render_settings(me: dict) -> None:
    st.markdown("# Settings")
    st.caption("Manage your profile and how NEXORA PULSE behaves.")
    st.markdown("### Profile")
    c1, c2 = st.columns([1, 3], vertical_alignment="center")
    with c1:
        st.html(profile_avatar_html(me, 88))
    with c2:
        st.markdown(f"**{esc(me['display_name'])}**")
        st.caption(f"@{esc(me['username'])} · {esc(me['pulse_id'])}")
    upload = st.file_uploader("Profile picture", type=["png", "jpg", "jpeg", "webp"],
                              key="settings_profile_upload", help="Choose a PNG, JPG, or WEBP image (max 5 MB).")
    if upload is not None:
        raw = upload.getvalue()
        if len(raw) > 5 * 1024 * 1024:
            st.error("Profile pictures must be 5 MB or smaller.")
        else:
            st.image(raw, caption="Picture preview", width=150)
    st.markdown("### Notifications")
    sounds = st.toggle("Play notification sounds", value=bool(me.get("sound_enabled", 1)), key="settings_sound_enabled")
    sound_names = {"classic": "Classic", "soft": "Soft", "chime": "Chime"}
    style = st.selectbox("Notification sound", options=list(sound_names),
                         format_func=lambda value: sound_names[value],
                         index=list(sound_names).index(me.get("sound_style", "classic") if me.get("sound_style", "classic") in sound_names else "classic"),
                         key="settings_sound_style", disabled=not sounds)
    if st.button("Save settings", key="save_settings_btn", type="primary", width="stretch"):
        try:
            picture_bytes = upload.getvalue() if upload is not None and len(upload.getvalue()) <= 5 * 1024 * 1024 else None
            picture_mime = upload.type if upload is not None and picture_bytes is not None else None
            save_user_settings(me["id"], sounds, style, picture_bytes, picture_mime,
                               update_picture=upload is not None and picture_bytes is not None)
            st.session_state.sound_on = bool(sounds)
            st.toast("Settings saved.")
            st.rerun()
        except (sqlite3.Error, ValueError) as exc:
            st.error(f"Could not save settings: {exc}")
    if me.get("profile_picture") and st.button("Remove profile picture", key="remove_profile_picture"):
        try:
            save_user_settings(me["id"], bool(me.get("sound_enabled", 1)), me.get("sound_style", "classic"),
                               None, None, update_picture=True)
            st.toast("Profile picture removed.")
            st.rerun()
        except sqlite3.Error as exc:
            st.error(f"Could not remove profile picture: {exc}")
    st.divider()
    st.markdown("### Account")
    st.caption("You can safely sign out. Your account and chat history will remain saved on this device/server database.")
    if st.button("Log out", key="settings_logout_btn", icon=":material/logout:"):
        log_out()
        st.rerun()


def render_main(me: dict) -> None:
    if st.session_state.get("side_view") == "settings":
        render_settings(me)
        return
    contact_id = st.session_state.get("active_contact")
    if not contact_id:
        render_welcome(me)
        return
    contact = get_user(contact_id)
    conv = get_conversation(me["id"], contact_id) if contact else None
    if contact is None or conv is None:
        st.session_state.active_contact = None
        st.session_state.in_call = None
        render_welcome(me)
        return

    render_chat_header(me, contact, conv)

    if st.session_state.get("in_call") == conv["id"]:
        render_call(me, contact, conv)
        return

    # Attachments and voice recording; composer accepts very long pasted text.
    with st.popover("＋ Attach media", icon=":material/attach_file:"):
        with st.form(f"upload_form_{conv['id']}", clear_on_submit=True):
            uploaded = st.file_uploader(
                "Choose an image, audio, or video",
                type=["png", "jpg", "jpeg", "gif", "webp", "mp3", "wav", "m4a",
                      "ogg", "aac", "mp4", "mov", "webm", "m4v"],
                accept_multiple_files=False,
                help="Maximum file size: 20 MB.",
                key=f"media_upload_{conv['id']}",
            )
            upload_submit = st.form_submit_button("Send attachment", type="primary", width="stretch")
        if upload_submit:
            if uploaded is None:
                st.warning("Choose a file first.")
            else:
                mime = uploaded.type or ""
                if not mime.startswith(("image/", "audio/", "video/")):
                    ext = Path(uploaded.name).suffix.lower()
                    mime = {
                        ".png":"image/png", ".jpg":"image/jpeg", ".jpeg":"image/jpeg",
                        ".gif":"image/gif", ".webp":"image/webp", ".mp3":"audio/mpeg",
                        ".wav":"audio/wav", ".m4a":"audio/mp4", ".ogg":"audio/ogg",
                        ".aac":"audio/aac", ".mp4":"video/mp4", ".mov":"video/quicktime",
                        ".webm":"video/webm", ".m4v":"video/x-m4v",
                    }.get(ext, mime)
                ok, msg = send_attachment(me["id"], conv["id"], uploaded.name, mime, uploaded.getvalue())
                (st.toast if ok else st.error)(msg)
                if ok:
                    st.rerun()

        st.divider()
        st.caption("Or record a voice message")
        rec_version = st.session_state.get(f"audio_record_version_{conv['id']}", 0)
        recording = st.audio_input("Record audio", key=f"audio_record_{conv['id']}_{rec_version}")
        if recording is not None:
            st.audio(recording)
            if st.button("Send voice message", key=f"send_recording_{conv['id']}_{rec_version}", type="primary"):
                ok, msg = send_attachment(
                    me["id"], conv["id"], "voice-message.wav",
                    recording.type or "audio/wav", recording.getvalue()
                )
                (st.toast if ok else st.error)(msg)
                if ok:
                    st.session_state[f"audio_record_version_{conv['id']}"] = rec_version + 1
                    st.rerun()

    draft = st.chat_input(
        f"Message {contact['display_name']} — paste long text here",
        key=f"composer_{conv['id']}",
        max_chars=MAX_MESSAGE_LEN,
    )
    if draft:
        ok, msg = send_message(me["id"], conv["id"], draft)
        if not ok:
            st.error(msg)

    query = st.session_state.get(f"msg_search_{conv['id']}", "") or ""
    st.fragment(chat_body, run_every=CHAT_REFRESH_SECONDS)(me["id"], conv["id"], contact["id"], query)


# ─────────────────────────────────────────────────────────────────────────────
# Notification sounds (generated in the browser with the Web Audio API)
# ─────────────────────────────────────────────────────────────────────────────
NOTIFY_REFRESH_SECONDS = 2

_AUDIO_HELPER_JS = """
(function(){
  if (window.nxSound) return;
  var ctx = null;
  function getCtx(){
    var C = window.AudioContext || window.webkitAudioContext;
    if (!C) return null;
    if (!ctx) ctx = new C();
    if (ctx.state === "suspended") { try { ctx.resume(); } catch(e) {} }
    return ctx;
  }
  function tone(c, freq, start, dur, vol){
    var o = c.createOscillator(), g = c.createGain(), t = c.currentTime + start;
    o.type = "sine"; o.frequency.value = freq;
    g.gain.setValueAtTime(0.0001, t);
    g.gain.exponentialRampToValueAtTime(vol, t + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, t + dur);
    o.connect(g); g.connect(c.destination); o.start(t); o.stop(t + dur + 0.05);
  }
  window.nxSound = function(kind){
    try {
      var c = getCtx(); if (!c) return;
      if (kind === "ring") {
        for (var i = 0; i < 3; i++) { tone(c, 740, i*1.1, .35, .2); tone(c, 988, i*1.1 + .4, .35, .2); }
      } else if (kind === "soft") {
        tone(c, 660, 0, .20, .10);
      } else if (kind === "chime") {
        tone(c, 1046, 0, .12, .15); tone(c, 1568, .13, .22, .13);
      } else {
        tone(c, 880, 0, .14, .18); tone(c, 1320, .12, .24, .16);
      }
    } catch(e) {}
  };
  // browsers only allow sound after the person has interacted with the page
  function unlock(){ getCtx(); }
  document.addEventListener("click", unlock, {once: true});
  document.addEventListener("keydown", unlock, {once: true});
})();
"""


def audio_helper_html() -> str:
    return f"<script>{_AUDIO_HELPER_JS}</script>"


def sound_html(kind: str) -> str:
    # The nonce makes every emission unique so the browser runs it again.
    return f"<script>/*nx-sound:{kind}:{time.time_ns()}*/{_AUDIO_HELPER_JS}window.nxSound('{kind}');</script>"


def incoming_events(me: int):
    """Newest message id sent *to* me, plus calls started by contacts."""
    with db() as cn:
        newest = cn.execute(
            "SELECT COALESCE(MAX(m.id), 0) FROM messages m "
            "JOIN conversations cv ON cv.id = m.conversation_id "
            "JOIN friendships f ON f.user_a_id = cv.user_a_id AND f.user_b_id = cv.user_b_id "
            "WHERE m.sender_id <> ? AND (cv.user_a_id = ? OR cv.user_b_id = ?)",
            (me, me, me),
        ).fetchone()[0]
        calls = cn.execute(
            "SELECT cv.id, cv.call_started_by, cv.call_started_at FROM conversations cv "
            "JOIN friendships f ON f.user_a_id = cv.user_a_id AND f.user_b_id = cv.user_b_id "
            "WHERE (cv.user_a_id = ? OR cv.user_b_id = ?) "
            "AND cv.call_started_by IS NOT NULL AND cv.call_started_by <> ?",
            (me, me, me),
        ).fetchall()
    return newest, [dict(r) for r in calls]


def notifier_body(me_id: int) -> None:
    """Plays a ping for new messages and a ring for incoming calls (fragment)."""
    ss = st.session_state
    newest, calls = incoming_events(me_id)
    play = None

    previous = ss.get("_notif_msg_id")
    if previous is None:
        ss["_notif_msg_id"] = newest           # first run after login: no sound for old messages
    else:
        if newest > previous:
            play = "ping"
        ss["_notif_msg_id"] = max(previous, newest)

    rung = ss.setdefault("_rung_calls", set())
    for call in calls:
        key = (call["id"], call["call_started_at"])
        if key in rung:
            continue
        rung.add(key)
        if active_call(call) and ss.get("in_call") != call["id"] and previous is not None:
            play = "ring"
        # (previous is None: a call that was already running at login is not rung)

    if play and ss.get("sound_on", True):
        sound_kind = "ring" if play == "ring" else ss.get("sound_style", "classic")
        st.html(sound_html(sound_kind), unsafe_allow_javascript=True)


# ─────────────────────────────────────────────────────────────────────────────
# Entry point
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    st.set_page_config(page_title=APP_NAME, page_icon="🌌", layout="wide", initial_sidebar_state="auto")
    try:
        _init_once(str(DB_PATH))
    except sqlite3.Error as exc:
        st.error(f"The database could not be opened: {exc}")
        st.stop()
    inject_css()
    init_state()

    try:
        if st.session_state.user_id is None:
            render_auth()
            return
        me = get_user(st.session_state.user_id)
        if me is None:  # account vanished (e.g. database replaced)
            log_out()
            st.rerun()
        touch_presence(me["id"])
        st.session_state.sound_on = bool(me.get("sound_enabled", 1))
        st.session_state.sound_style = me.get("sound_style", "classic")
        st.html(audio_helper_html(), unsafe_allow_javascript=True)
        render_sidebar(me)
        render_main(me)
        st.fragment(notifier_body, run_every=NOTIFY_REFRESH_SECONDS)(me["id"])
    except sqlite3.Error as exc:
        st.error(f"Database error: {exc}. Please try again.")


if __name__ == "__main__":
    main()
