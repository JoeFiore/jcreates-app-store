"""MineDeck app state: paths, JSON-backed settings, small helpers."""
from __future__ import annotations

import datetime
import json
import os
import secrets
import threading

DATA_ROOT = os.environ.get("DATA_ROOT", "/data")
SERVER_DIR = os.environ.get("SERVER_DIR", os.path.join(DATA_ROOT, "server"))
BACKUPS_DIR = os.path.join(DATA_ROOT, "backups")
TRASH_DIR = os.path.join(DATA_ROOT, "trash")
STATE_FILE = os.path.join(DATA_ROOT, "state.json")

DEFAULT_SETTINGS = {
    "backup_enabled": True,
    "backup_hour": 4,        # 04:00 server time
    "retention_days": 3,     # daily backups kept
    "trash_days": 30,        # recycle bin retention
    "sounds": True,
}

_lock = threading.Lock()


def time_now() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def load_state() -> dict:
    with _lock:
        if not os.path.exists(STATE_FILE):
            return {}
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)


def save_state(st: dict) -> None:
    with _lock:
        os.makedirs(DATA_ROOT, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=2)


def merge_state(update: dict) -> dict:
    st = load_state()
    st.update(update)
    save_state(st)
    return st


def get_settings() -> dict:
    st = load_state()
    s = dict(DEFAULT_SETTINGS)
    s.update(st.get("settings", {}))
    return s


def set_settings(update: dict) -> dict:
    st = load_state()
    s = dict(DEFAULT_SETTINGS)
    s.update(st.get("settings", {}))
    for k in DEFAULT_SETTINGS:
        if k in update:
            s[k] = update[k]
    st["settings"] = s
    save_state(st)
    return s


def get_rcon_password() -> str:
    st = load_state()
    pw = st.get("rcon_password")
    if not pw:
        pw = secrets.token_urlsafe(16)
        merge_state({"rcon_password": pw})
    return pw


def note_event(kind: str, detail: str) -> None:
    merge_state({f"last_{kind}": {"at": time_now(), "detail": detail[:300]}})
