"""
Unified Planner SQLite Store (`data/productivity.db`) for Tasks, Reminders, and Calendar Events.
Every record carries cloud-sync metadata (`origin`, `external_id`, `sync_status`, `remote_updated_at`)
so future Google Calendar / Notion MCP adapters synchronize cleanly without duplicate records.
"""
from datetime import datetime, timedelta, timezone
import re
import sqlite3
import time
from typing import Any
from uuid import uuid4

from app.productivity import store as base_store

_DUEDATE_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DUETIME_24_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_DUETIME_12_RE = re.compile(r"^(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*(am|pm)$", re.IGNORECASE)

VALID_CATEGORIES = {"engineering", "robotics", "daily", "personal"}
VALID_PRIORITIES = {"normal", "high", "urgent"}
VALID_ORIGINS = {"local", "google", "notion"}


def _connect() -> sqlite3.Connection:
    conn = base_store._connect()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT 'engineering',
            priority TEXT NOT NULL DEFAULT 'normal',
            due_date TEXT NOT NULL DEFAULT '',
            due_time TEXT NOT NULL DEFAULT '',
            remind_at TEXT NOT NULL DEFAULT '',
            notified INTEGER NOT NULL DEFAULT 0,
            done INTEGER NOT NULL DEFAULT 0,
            origin TEXT NOT NULL DEFAULT 'local',
            external_id TEXT NOT NULL DEFAULT '',
            sync_status TEXT NOT NULL DEFAULT 'local_only',
            remote_updated_at REAL NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS calendar_events (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            event_date TEXT NOT NULL,
            start_time TEXT NOT NULL DEFAULT '',
            end_time TEXT NOT NULL DEFAULT '',
            all_day INTEGER NOT NULL DEFAULT 0,
            color TEXT NOT NULL DEFAULT '#22d3ee',
            origin TEXT NOT NULL DEFAULT 'local',
            external_id TEXT NOT NULL DEFAULT '',
            sync_status TEXT NOT NULL DEFAULT 'local_only',
            remote_updated_at REAL NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_due_date ON tasks(due_date, done)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_date ON calendar_events(event_date, start_time)")
    return conn


def _today_date_str() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def normalize_due_date(raw: str | None) -> str:
    val = (raw or "").strip().lower()
    if not val:
        return ""
    if val in {"today", "tonight", "aaj"}:
        return _today_date_str()
    if val in {"tomorrow", "kal"}:
        return (datetime.now().astimezone() + timedelta(days=1)).strftime("%Y-%m-%d")
    if _DUEDATE_ISO_RE.match(val):
        return val
    try:
        parsed = datetime.fromisoformat(val)
        return parsed.strftime("%Y-%m-%d")
    except Exception:
        return ""


_REL_DELAY_RE = re.compile(r"^(?:in\s+)?(\d+)\s*(min|mins|minute|minutes|m|hr|hrs|hour|hours|h)\b", re.IGNORECASE)


def resolve_relative_minutes(raw_time: str | None = None, in_minutes: int = 0) -> int:
    if in_minutes and int(in_minutes) > 0:
        return int(in_minutes)
    val = (raw_time or "").strip()
    if not val:
        return 0
    m = _REL_DELAY_RE.match(val)
    if not m:
        return 0
    qty = int(m.group(1))
    unit = m.group(2).lower()
    return qty * 60 if unit.startswith("h") else qty


def normalize_due_time(raw: str | None) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    m24 = _DUETIME_24_RE.match(val)
    if m24:
        return f"{int(m24.group(1)):02d}:{m24.group(2)}"
    m12 = _DUETIME_12_RE.match(val)
    if m12:
        hour = int(m12.group(1))
        minute = int(m12.group(2) or 0)
        ampm = m12.group(3).lower()
        if ampm == "pm" and hour != 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        return f"{hour:02d}:{minute:02d}"
    return ""


def _build_remind_at(due_date: str, due_time: str) -> str:
    if not due_date or not due_time:
        return ""
    try:
        local_tz = datetime.now().astimezone().tzinfo
        dt = datetime.strptime(f"{due_date} {due_time}", "%Y-%m-%d %H:%M").replace(tzinfo=local_tz)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return ""


def _serialize_task(row: sqlite3.Row) -> dict[str, Any]:
    today = _today_date_str()
    now_hhmm = datetime.now().astimezone().strftime("%H:%M")
    due_date = str(row["due_date"] or "")
    due_time = str(row["due_time"] or "")
    done = bool(row["done"])
    overdue = bool(
        not done
        and due_date
        and (due_date < today or (due_date == today and due_time and due_time < now_hhmm))
    )
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "notes": str(row["notes"] or ""),
        "category": str(row["category"] or "engineering"),
        "priority": str(row["priority"] or "normal"),
        "dueDate": due_date,
        "dueTime": due_time,
        "remindAt": str(row["remind_at"] or ""),
        "done": done,
        "overdue": overdue,
        "origin": str(row["origin"] or "local"),
        "externalId": str(row["external_id"] or ""),
        "syncStatus": str(row["sync_status"] or "local_only"),
        "createdAt": float(row["created_at"] or 0),
        "updatedAt": float(row["updated_at"] or 0),
    }


def _compute_task_counts(tasks: list[dict[str, Any]]) -> dict[str, int]:
    today = _today_date_str()
    return {
        "all": len(tasks),
        "active": sum(1 for t in tasks if not t["done"]),
        "today": sum(1 for t in tasks if not t["done"] and t["dueDate"] == today),
        "upcoming": sum(1 for t in tasks if not t["done"] and bool(t["dueDate"]) and t["dueDate"] >= today),
        "overdue": sum(1 for t in tasks if t["overdue"]),
        "completed": sum(1 for t in tasks if t["done"]),
    }


def list_tasks(filter_mode: str = "all", date_str: str | None = None) -> dict[str, Any]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM tasks
            ORDER BY done ASC,
                     CASE WHEN due_date = '' THEN 1 ELSE 0 END ASC,
                     due_date ASC,
                     due_time ASC,
                     created_at DESC
            """
        ).fetchall()
    all_items = [_serialize_task(r) for r in rows]
    counts = _compute_task_counts(all_items)

    today = _today_date_str()
    clean_date = normalize_due_date(date_str) if date_str else ""
    mode = (filter_mode or "all").strip().lower()

    if clean_date:
        filtered = [t for t in all_items if t["dueDate"] == clean_date]
    elif mode == "today":
        filtered = [t for t in all_items if not t["done"] and t["dueDate"] == today]
    elif mode in {"upcoming", "scheduled"}:
        filtered = [t for t in all_items if not t["done"] and bool(t["dueDate"]) and t["dueDate"] >= today]
    elif mode == "overdue":
        filtered = [t for t in all_items if t["overdue"]]
    elif mode == "completed":
        filtered = [t for t in all_items if t["done"]]
    else:
        filtered = all_items

    return {"tasks": filtered, "counts": counts}


def create_task(
    title: str,
    due_date: str = "",
    due_time: str = "",
    priority: str = "normal",
    category: str = "engineering",
    origin: str = "local",
    notes: str = "",
    in_minutes: int = 0,
) -> dict[str, Any]:
    clean_title = (title or "").strip()[:300]
    if not clean_title:
        raise ValueError("Task title cannot be empty.")

    rel_mins = resolve_relative_minutes(due_time, in_minutes=in_minutes)
    if rel_mins > 0:
        target_utc = datetime.now(timezone.utc) + timedelta(minutes=rel_mins)
        target_local = target_utc.astimezone()
        norm_date = target_local.strftime("%Y-%m-%d")
        norm_time = target_local.strftime("%H:%M")
        remind_at = target_utc.isoformat()
    else:
        norm_date = normalize_due_date(due_date)
        norm_time = normalize_due_time(due_time)
        if norm_time and not norm_date:
            norm_date = _today_date_str()
        remind_at = _build_remind_at(norm_date, norm_time)

    clean_priority = priority.lower() if (priority or "").lower() in VALID_PRIORITIES else "normal"
    clean_category = category.lower() if (category or "").lower() in VALID_CATEGORIES else "engineering"
    clean_origin = origin.lower() if (origin or "").lower() in VALID_ORIGINS else "local"
    sync_status = "pending_push" if clean_origin in {"google", "notion"} else "local_only"

    tid = f"task-{uuid4().hex[:10]}"
    now = time.time()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO tasks (
                id, title, notes, category, priority, due_date, due_time, remind_at,
                notified, done, origin, external_id, sync_status, remote_updated_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, '', ?, 0, ?, ?)
            """,
            (
                tid,
                clean_title,
                (notes or "").strip()[:1000],
                clean_category,
                clean_priority,
                norm_date,
                norm_time,
                remind_at,
                clean_origin,
                sync_status,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone()
    base_store._wake_scheduler()
    return _serialize_task(row)


def update_task(task_id: str, **updates: Any) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            return None

        title = (str(updates["title"]).strip()[:300] if updates.get("title") is not None else str(row["title"]))
        if not title:
            raise ValueError("Task title cannot be empty.")

        notes = str(updates["notes"]).strip()[:1000] if updates.get("notes") is not None else str(row["notes"])
        category = (
            str(updates["category"]).lower()
            if updates.get("category") is not None and str(updates["category"]).lower() in VALID_CATEGORIES
            else str(row["category"])
        )
        priority = (
            str(updates["priority"]).lower()
            if updates.get("priority") is not None and str(updates["priority"]).lower() in VALID_PRIORITIES
            else str(row["priority"])
        )
        origin = (
            str(updates["origin"]).lower()
            if updates.get("origin") is not None and str(updates["origin"]).lower() in VALID_ORIGINS
            else str(row["origin"])
        )
        due_date = normalize_due_date(updates["due_date"]) if "due_date" in updates and updates["due_date"] is not None else str(row["due_date"])
        due_time = normalize_due_time(updates["due_time"]) if "due_time" in updates and updates["due_time"] is not None else str(row["due_time"])
        if due_time and not due_date:
            due_date = _today_date_str()
        if not due_date:
            due_time = ""

        done = int(bool(updates["done"])) if "done" in updates and updates["done"] is not None else int(row["done"])
        remind_at = _build_remind_at(due_date, due_time)
        notified = 0 if (remind_at != str(row["remind_at"]) or done == 0 and int(row["done"]) == 1) else int(row["notified"])
        sync_status = "pending_push" if origin in {"google", "notion"} else "local_only"
        now = time.time()

        conn.execute(
            """
            UPDATE tasks
            SET title = ?, notes = ?, category = ?, priority = ?, due_date = ?, due_time = ?,
                remind_at = ?, notified = ?, done = ?, origin = ?, sync_status = ?, updated_at = ?
            WHERE id = ?
            """,
            (title, notes, category, priority, due_date, due_time, remind_at, notified, done, origin, sync_status, now, task_id),
        )
        updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
    base_store._wake_scheduler()
    return _serialize_task(updated)


def toggle_task(task_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        if not row:
            return None
        new_done = 0 if int(row["done"]) else 1
    return update_task(task_id, done=bool(new_done))


def delete_task(task_id: str) -> bool:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cur.rowcount > 0


def _find_record_by_title_or_id(conn: sqlite3.Connection, table: str, query: str, order_by: str) -> sqlite3.Row | None:
    q = (query or "").strip()
    if not q:
        return None
    exact = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (q,)).fetchone()
    if exact:
        return exact
    q_lower = q.lower()
    rows = conn.execute(f"SELECT * FROM {table} ORDER BY {order_by}").fetchall()
    for r in rows:
        if str(r["title"]).lower() == q_lower:
            return r
    for r in rows:
        if q_lower in str(r["title"]).lower():
            return r
    return None


def find_task_by_title_or_id(query: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = _find_record_by_title_or_id(conn, "tasks", query, "done ASC, updated_at DESC")
    return _serialize_task(row) if row else None


_PENDING_ALERTS: list[dict[str, Any]] = []


def pop_due_reminders() -> list[dict[str, Any]]:
    """Find newly due unnotified reminders, mark them notified, log notifications, and queue alerts."""
    from app.productivity.notifications_store import create_notification

    now_iso = datetime.now(timezone.utc).isoformat()
    with _connect() as conn:
        due_rows = conn.execute(
            """
            SELECT * FROM tasks
            WHERE done = 0 AND remind_at != '' AND remind_at <= ? AND notified = 0
            ORDER BY remind_at ASC
            """,
            (now_iso,),
        ).fetchall()
        if not due_rows:
            return []
        ids = [str(r["id"]) for r in due_rows]
        conn.executemany("UPDATE tasks SET notified = 1 WHERE id = ?", [(tid,) for tid in ids])
        for r in due_rows:
            due_part = f" • Due {r['due_time']}" if str(r["due_time"] or "") else ""
            create_notification(
                kind="reminder",
                title=f"Reminder: {r['title']}",
                body=f"{str(r['category'] or 'engineering').capitalize()} • {str(r['priority'] or 'normal')}{due_part}",
                ref_id=str(r["id"]),
                action_tab="tasks",
                conn=conn,
            )
    alerts = [_serialize_task(r) for r in due_rows]
    _PENDING_ALERTS.extend(alerts)
    return alerts


def drain_pending_alerts() -> list[dict[str, Any]]:
    pop_due_reminders()
    drained = list(_PENDING_ALERTS)
    _PENDING_ALERTS.clear()
    return drained


# --- Calendar Events CRUD & Unified Month View ---

def _serialize_event(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "title": str(row["title"]),
        "description": str(row["description"] or ""),
        "eventDate": str(row["event_date"]),
        "startTime": str(row["start_time"] or ""),
        "endTime": str(row["end_time"] or ""),
        "allDay": bool(row["all_day"]),
        "color": str(row["color"] or "#22d3ee"),
        "origin": str(row["origin"] or "local"),
        "externalId": str(row["external_id"] or ""),
        "syncStatus": str(row["sync_status"] or "local_only"),
        "createdAt": float(row["created_at"] or 0),
        "updatedAt": float(row["updated_at"] or 0),
    }


def create_event(
    title: str,
    event_date: str,
    start_time: str = "",
    end_time: str = "",
    all_day: bool = False,
    color: str = "#22d3ee",
    origin: str = "local",
    description: str = "",
) -> dict[str, Any]:
    clean_title = (title or "").strip()[:300]
    if not clean_title:
        raise ValueError("Event title cannot be empty.")

    norm_date = normalize_due_date(event_date)
    if not norm_date:
        raise ValueError("Valid event_date ('YYYY-MM-DD', 'today', or 'tomorrow') is required.")

    norm_start = "" if all_day else normalize_due_time(start_time)
    norm_end = "" if all_day else normalize_due_time(end_time)
    clean_origin = origin.lower() if (origin or "").lower() in VALID_ORIGINS else "local"
    sync_status = "pending_push" if clean_origin in {"google", "notion"} else "local_only"
    clean_color = (color or "#22d3ee").strip()[:24]

    eid = f"evt-{uuid4().hex[:10]}"
    now = time.time()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO calendar_events (
                id, title, description, event_date, start_time, end_time, all_day,
                color, origin, external_id, sync_status, remote_updated_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, 0, ?, ?)
            """,
            (
                eid,
                clean_title,
                (description or "").strip()[:1000],
                norm_date,
                norm_start,
                norm_end,
                int(bool(all_day)),
                clean_color,
                clean_origin,
                sync_status,
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM calendar_events WHERE id = ?", (eid,)).fetchone()
    return _serialize_event(row)


def update_event(event_id: str, **updates: Any) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute("SELECT * FROM calendar_events WHERE id = ?", (event_id,)).fetchone()
        if not row:
            return None

        title = str(updates["title"]).strip()[:300] if updates.get("title") is not None else str(row["title"])
        if not title:
            raise ValueError("Event title cannot be empty.")
        description = (
            str(updates["description"]).strip()[:1000]
            if updates.get("description") is not None
            else str(row["description"])
        )
        event_date = (
            normalize_due_date(updates["event_date"])
            if updates.get("event_date") is not None
            else str(row["event_date"])
        )
        if not event_date:
            raise ValueError("Valid event_date is required.")

        all_day = int(bool(updates["all_day"])) if updates.get("all_day") is not None else int(row["all_day"])
        start_time = (
            "" if all_day
            else (
                normalize_due_time(updates["start_time"])
                if "start_time" in updates and updates["start_time"] is not None
                else str(row["start_time"])
            )
        )
        end_time = (
            "" if all_day
            else (
                normalize_due_time(updates["end_time"])
                if "end_time" in updates and updates["end_time"] is not None
                else str(row["end_time"])
            )
        )
        color = str(updates["color"]).strip()[:24] if updates.get("color") else str(row["color"])
        origin = (
            str(updates["origin"]).lower()
            if updates.get("origin") is not None and str(updates["origin"]).lower() in VALID_ORIGINS
            else str(row["origin"])
        )
        sync_status = "pending_push" if origin in {"google", "notion"} else "local_only"
        now = time.time()

        conn.execute(
            """
            UPDATE calendar_events
            SET title = ?, description = ?, event_date = ?, start_time = ?, end_time = ?,
                all_day = ?, color = ?, origin = ?, sync_status = ?, updated_at = ?
            WHERE id = ?
            """,
            (title, description, event_date, start_time, end_time, all_day, color, origin, sync_status, now, event_id),
        )
        updated = conn.execute("SELECT * FROM calendar_events WHERE id = ?", (event_id,)).fetchone()
    return _serialize_event(updated)


def delete_event(event_id: str) -> bool:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM calendar_events WHERE id = ?", (event_id,))
        return cur.rowcount > 0


def find_event_by_title_or_id(query: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = _find_record_by_title_or_id(conn, "calendar_events", query, "event_date ASC, updated_at DESC")
    return _serialize_event(row) if row else None


def get_calendar_month_payload(month_str: str | None = None) -> dict[str, Any]:
    clean_month = (month_str or "").strip()
    if not re.match(r"^\d{4}-\d{2}$", clean_month):
        clean_month = datetime.now().astimezone().strftime("%Y-%m")
    like_prefix = f"{clean_month}-%"
    with _connect() as conn:
        event_rows = conn.execute(
            """
            SELECT * FROM calendar_events
            WHERE event_date LIKE ?
            ORDER BY event_date ASC, all_day DESC, start_time ASC, created_at ASC
            """,
            (like_prefix,),
        ).fetchall()
        task_rows = conn.execute(
            """
            SELECT * FROM tasks
            WHERE due_date LIKE ?
            ORDER BY due_date ASC, done ASC, due_time ASC, created_at ASC
            """,
            (like_prefix,),
        ).fetchall()
    return {
        "month": clean_month,
        "events": [_serialize_event(r) for r in event_rows],
        "tasks": [_serialize_task(r) for r in task_rows],
    }


def list_calendar_range(start_date: str, end_date: str) -> dict[str, Any]:
    with _connect() as conn:
        event_rows = conn.execute(
            """
            SELECT * FROM calendar_events
            WHERE event_date >= ? AND event_date <= ?
            ORDER BY event_date ASC, all_day DESC, start_time ASC
            """,
            (start_date, end_date),
        ).fetchall()
        task_rows = conn.execute(
            """
            SELECT * FROM tasks
            WHERE due_date >= ? AND due_date <= ?
            ORDER BY due_date ASC, done ASC, due_time ASC
            """,
            (start_date, end_date),
        ).fetchall()
    return {
        "events": [_serialize_event(r) for r in event_rows],
        "tasks": [_serialize_task(r) for r in task_rows],
    }
