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
MAX_AVATAR_BYTES = 5 * 1024 * 1024       # 5 MB per profile picture
ALLOWED_AVATAR_TYPES = ["png", "jpg", "jpeg", "webp"]
ALLOWED_MEDIA_TYPES = [
    "png", "jpg", "jpeg", "gif", "webp",
    "mp3", "wav", "m4a", "ogg", "aac",
    "mp4", "mov", "webm", "m4v",
]

PAGE_SIZE = 150                 # messages loaded per conversation view
CHAT_REFRESH_SECONDS = 2        # live message refresh
SIDEBAR_REFRESH_SECONDS = 3     # contact list / previews / unread refresh
NOTIFY_REFRESH_SECONDS = 2      # notification sound check interval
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
