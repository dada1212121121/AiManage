"""SQLite Fast Persistent Database & Hot Cache Engine.

High-performance, WAL-mode SQLite database storing all agent accounts,
quotas, process summaries, and overview stats for instantaneous sub-millisecond retrieval.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

DB_PATH = Path(os.environ.get("AGY_DATA_DIR", "/data/AiManage/data")) / "aimanage.sqlite3"
DB_PATH.parent.mkdir(parents=True, exist_ok=True)

_LOCAL = threading.local()
_WRITE_LOCK = threading.Lock()
_WAL_INITIALIZED_PATHS: set[str] = set()
_INIT_LOCK = threading.Lock()


def _configure_connection(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA busy_timeout = 10000;")
    conn.execute("PRAGMA synchronous = NORMAL;")
    conn.execute("PRAGMA temp_store = MEMORY;")
    conn.execute("PRAGMA cache_size = -64000;")  # 64MB cache
    conn.row_factory = sqlite3.Row


def get_db() -> sqlite3.Connection:
    """Return a thread-local SQLite connection bound to the current DB_PATH."""
    db_path_str = str(DB_PATH)
    conn: Optional[sqlite3.Connection] = getattr(_LOCAL, "conn", None)
    bound_path: Optional[str] = getattr(_LOCAL, "db_path", None)
    if conn is not None and bound_path == db_path_str:
        return conn

    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _LOCAL.conn = None
        _LOCAL.db_path = None

    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path_str, timeout=10.0, check_same_thread=False)
    _configure_connection(conn)
    _LOCAL.conn = conn
    _LOCAL.db_path = db_path_str
    return conn


def close_thread_db() -> None:
    """Close the current thread's cached SQLite connection, if any."""
    conn: Optional[sqlite3.Connection] = getattr(_LOCAL, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        _LOCAL.conn = None
        _LOCAL.db_path = None


def init_db() -> None:
    """Initialize schema and enable WAL mode once per DB path."""
    db_path_str = str(DB_PATH)
    with _INIT_LOCK:
        conn = get_db()
        if db_path_str not in _WAL_INITIALIZED_PATHS:
            conn.execute("PRAGMA journal_mode = WAL;")
            _WAL_INITIALIZED_PATHS.add(db_path_str)
        with _WRITE_LOCK:
            with conn:
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS platform_cache (
                        platform TEXT PRIMARY KEY,
                        payload_json TEXT NOT NULL,
                        account_count INTEGER NOT NULL DEFAULT 0,
                        active_email TEXT,
                        updated_at REAL NOT NULL
                    );
                """)
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS accounts (
                        platform TEXT NOT NULL,
                        account_id TEXT NOT NULL,
                        email TEXT NOT NULL,
                        alias TEXT,
                        enabled INTEGER NOT NULL DEFAULT 1,
                        is_active INTEGER NOT NULL DEFAULT 0,
                        plan TEXT,
                        data_json TEXT NOT NULL,
                        updated_at REAL NOT NULL,
                        PRIMARY KEY (platform, account_id)
                    );
                """)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_accounts_plat ON accounts (platform);")


init_db()


def db_save_platform_payload(platform: str, payload: dict) -> None:
    """Store complete pre-rendered platform status for sub-millisecond query."""
    conn = get_db()
    now = time.time()
    accs = payload.get("accounts") or []
    active_email = payload.get("active_email") or payload.get("active_account")
    data_str = json.dumps(payload, ensure_ascii=False)
    rows = []
    for a in accs:
        aid = str(a.get("id") or a.get("email"))
        email = str(a.get("email") or aid)
        alias = a.get("alias") or ""
        enabled = 1 if a.get("enabled", True) else 0
        is_act = 1 if (a.get("is_active") or email == active_email) else 0
        plan = a.get("plan") or a.get("tier") or ((a.get("subscription") or {}).get("title") if isinstance(a.get("subscription"), dict) else None) or "PRO"
        rows.append((platform, aid, email, alias, enabled, is_act, plan, json.dumps(a, ensure_ascii=False), now))

    with _WRITE_LOCK:
        with conn:
            conn.execute("""
                INSERT INTO platform_cache (platform, payload_json, account_count, active_email, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(platform) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    account_count = excluded.account_count,
                    active_email = excluded.active_email,
                    updated_at = excluded.updated_at;
            """, (platform, data_str, len(accs), active_email, now))

            conn.execute("DELETE FROM accounts WHERE platform = ?", (platform,))
            if rows:
                conn.executemany("""
                    INSERT INTO accounts (platform, account_id, email, alias, enabled, is_active, plan, data_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(platform, account_id) DO UPDATE SET
                        email = excluded.email,
                        alias = excluded.alias,
                        enabled = excluded.enabled,
                        is_active = excluded.is_active,
                        plan = excluded.plan,
                        data_json = excluded.data_json,
                        updated_at = excluded.updated_at;
                """, rows)


def db_get_platform_payload(platform: str) -> Optional[dict]:
    """Instant query from SQLite DB."""
    conn = get_db()
    cur = conn.execute("SELECT payload_json FROM platform_cache WHERE platform = ?", (platform,))
    row = cur.fetchone()
    if row and row["payload_json"]:
        return json.loads(row["payload_json"])
    return None


def db_get_all_overview() -> dict:
    """Instant aggregation query from SQLite DB."""
    conn = get_db()
    cur = conn.execute("SELECT platform, account_count FROM platform_cache")
    res = {
        "antigravity": 0,
        "kiro": 0,
        "codex": 0,
        "claude": 0,
        "cursor": 0,
        "grok": 0,
    }
    for row in cur.fetchall():
        res[row["platform"]] = row["account_count"]
    return res
