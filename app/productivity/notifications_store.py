"""
Persistent notifications store and asyncio SSE hub for Rufus (`data/productivity.db`).
Handles due reminders, finished focus timers, DND state, and multi-process notification discovery.
"""
import asyncio
import sqlite3
import threading
import time
from typing import Any
from uuid import uuid4

from app.productivity import store

_NOTIFY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS notifications (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL DEFAULT '',
    ref_id TEXT NOT NULL DEFAULT '',
    action_tab TEXT NOT NULL DEFAULT 'assistant',
    bypass_dnd INTEGER NOT NULL DEFAULT 0,
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notifications_created ON notifications(created_at DESC);
"""


def _connect() -> sqlite3.Connection:
    conn = store._connect()
    conn.executescript(_NOTIFY_SCHEMA_SQL)
    return conn


def _serialize_notification(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "kind": str(row["kind"]),
        "title": str(row["title"]),
        "body": str(row["body"] or ""),
        "refId": str(row["ref_id"] or ""),
        "actionTab": str(row["action_tab"] or "assistant"),
        "bypassDnd": bool(row["bypass_dnd"]),
        "isRead": bool(row["is_read"]),
        "createdAt": float(row["created_at"] or 0),
    }


def _get_dnd_from_conn(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM productivity_meta WHERE key = 'dnd_enabled'").fetchone()
    return bool(row and str(row["value"]) == "1")


def get_dnd_enabled() -> bool:
    with _connect() as conn:
        return _get_dnd_from_conn(conn)


def create_notification(
    kind: str,
    title: str,
    body: str = "",
    ref_id: str = "",
    action_tab: str = "assistant",
    bypass_dnd: bool = False,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Insert a notification row into SQLite (optionally sharing an open transaction) and wake SSE."""
    clean_kind = kind if kind in {"reminder", "timer", "system"} else "system"
    clean_tab = action_tab if action_tab in {"assistant", "focus", "tasks", "calendar"} else "assistant"
    nid = f"ntf-{uuid4().hex[:12]}"
    now = time.time()

    def _insert(c: sqlite3.Connection) -> dict[str, Any]:
        c.executescript(_NOTIFY_SCHEMA_SQL)
        c.execute(
            """
            INSERT INTO notifications (
                id, kind, title, body, ref_id, action_tab, bypass_dnd, is_read, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                nid,
                clean_kind,
                (title or "Notification").strip()[:160],
                (body or "").strip()[:500],
                (ref_id or "").strip()[:120],
                clean_tab,
                1 if bypass_dnd else 0,
                now,
            ),
        )
        row = c.execute("SELECT * FROM notifications WHERE id = ?", (nid,)).fetchone()
        return _serialize_notification(row)

    if conn is not None:
        item = _insert(conn)
    else:
        with _connect() as local_conn:
            item = _insert(local_conn)
        wake_scheduler()
    return item


def set_dnd_enabled(enabled: bool) -> dict[str, Any]:
    flag = "1" if enabled else "0"
    with _connect() as conn:
        conn.execute("INSERT OR REPLACE INTO productivity_meta (key, value) VALUES ('dnd_enabled', ?)", (flag,))
        title = "Do Not Disturb enabled" if enabled else "Do Not Disturb disabled"
        body = (
            "Pop-up banners and chimes are silenced; alerts still collect here."
            if enabled
            else "Pop-up banners and chimes are active again."
        )
        notif = create_notification(
            kind="system",
            title=title,
            body=body,
            action_tab="assistant",
            bypass_dnd=True,
            conn=conn,
        )
    wake_scheduler()
    payload = list_notifications()
    payload["notification"] = notif
    return payload


def list_notifications(limit: int = 40) -> dict[str, Any]:
    safe_limit = max(1, min(100, int(limit)))
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM notifications ORDER BY created_at DESC LIMIT ?",
            (safe_limit,),
        ).fetchall()
        unread_row = conn.execute("SELECT COUNT(*) AS cnt FROM notifications WHERE is_read = 0").fetchone()
        dnd_enabled = _get_dnd_from_conn(conn)
    return {
        "notifications": [_serialize_notification(r) for r in rows],
        "unreadCount": int(unread_row["cnt"]) if unread_row else 0,
        "dndEnabled": dnd_enabled,
    }


def mark_notification_read(notification_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        cur = conn.execute("UPDATE notifications SET is_read = 1 WHERE id = ?", (notification_id,))
        if cur.rowcount == 0:
            return None
    return list_notifications()


def mark_all_notifications_read() -> dict[str, Any]:
    with _connect() as conn:
        conn.execute("UPDATE notifications SET is_read = 1 WHERE is_read = 0")
    return list_notifications()


def delete_notification(notification_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM notifications WHERE id = ?", (notification_id,))
        if cur.rowcount == 0:
            return None
    return list_notifications()


def clear_notifications() -> dict[str, Any]:
    with _connect() as conn:
        conn.execute("DELETE FROM notifications")
    return list_notifications()


def _get_max_rowid() -> int:
    with _connect() as conn:
        row = conn.execute("SELECT COALESCE(MAX(rowid), 0) AS max_id FROM notifications").fetchone()
        return int(row["max_id"]) if row else 0


def _fetch_since_rowid(after_rowid: int) -> tuple[int, list[dict[str, Any]], bool]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT rowid AS _rid, * FROM notifications WHERE rowid > ? ORDER BY rowid ASC",
            (after_rowid,),
        ).fetchall()
        dnd_enabled = _get_dnd_from_conn(conn)
    max_id = after_rowid
    items: list[dict[str, Any]] = []
    for r in rows:
        max_id = max(max_id, int(r["_rid"]))
        items.append(_serialize_notification(r))
    return max_id, items, dnd_enabled


class NotificationHub:
    """In-process pub-sub broadcaster and clock wakeup controller for FastAPI lifespan."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake_event: asyncio.Event | None = None
        self._last_rowid: int | None = None
        self._lock = threading.Lock()

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> asyncio.Event:
        with self._lock:
            self._loop = loop
            self._wake_event = asyncio.Event()
            if self._last_rowid is None:
                self._last_rowid = _get_max_rowid()
            return self._wake_event

    def reset_cursor(self) -> None:
        with self._lock:
            self._last_rowid = _get_max_rowid()

    def wake(self) -> None:
        with self._lock:
            loop = self._loop
            ev = self._wake_event
        if loop is not None and ev is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def flush_from_db(self) -> list[dict[str, Any]]:
        """Read any unseen SQLite notification rows (from FastAPI or MCP child processes) and broadcast."""
        with self._lock:
            if self._last_rowid is None:
                self._last_rowid = _get_max_rowid()
                return []
            next_rowid, new_items, dnd_enabled = _fetch_since_rowid(self._last_rowid)
            self._last_rowid = next_rowid

        if not new_items:
            return []

        for item in new_items:
            event = {
                "type": "notification",
                "notification": item,
                "dndEnabled": dnd_enabled,
            }
            for q in list(self._subscribers):
                try:
                    q.put_nowait(event)
                except asyncio.QueueFull:
                    pass
        return new_items


notification_hub = NotificationHub()


def wake_scheduler() -> None:
    notification_hub.wake()
