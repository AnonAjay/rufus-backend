"""
SQLite store for Rufus Focus & Timers (`data/productivity.db`).
Enforces strictly ONE active timer row (`id = 1`) at any time, persists focus session history,
presets CRUD, and foreground app-name usage accumulated during running focus sessions.
"""
from datetime import datetime, timedelta, timezone
import sqlite3
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

BASE_DIR = Path(__file__).resolve().parent.parent.parent
DB_PATH = BASE_DIR / "data" / "productivity.db"

DEFAULT_PRESETS = [
    ("p-25", "Pomodoro Sprint", 25 * 60, "focus"),
    ("p-50", "Deep Work Core", 50 * 60, "focus"),
    ("p-15", "Code Review", 15 * 60, "focus"),
    ("p-90", "Architecture Flow", 90 * 60, "focus"),
]


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS active_timer (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            label TEXT NOT NULL DEFAULT 'Focus Session',
            mode TEXT NOT NULL DEFAULT 'selection',
            profile TEXT NOT NULL DEFAULT 'deep',
            total_seconds INTEGER NOT NULL DEFAULT 1500,
            paused_remaining_seconds INTEGER NOT NULL DEFAULT 1500,
            started_at REAL NOT NULL DEFAULT 0,
            ends_at REAL NOT NULL DEFAULT 0,
            pause_started_at REAL NOT NULL DEFAULT 0,
            break_count INTEGER NOT NULL DEFAULT 0,
            total_break_seconds INTEGER NOT NULL DEFAULT 0,
            session_recorded INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS timer_presets (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            seconds INTEGER NOT NULL,
            type TEXT NOT NULL DEFAULT 'focus',
            is_custom INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS focus_sessions (
            id TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            duration_seconds INTEGER NOT NULL,
            profile TEXT NOT NULL DEFAULT 'deep',
            break_count INTEGER NOT NULL DEFAULT 0,
            total_break_seconds INTEGER NOT NULL DEFAULT 0,
            completed_at REAL NOT NULL,
            local_date TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS focus_app_usage (
            app_name TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'other',
            color TEXT NOT NULL DEFAULT '#38bdf8',
            seconds_spent INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL
        )
    """)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(focus_app_usage)").fetchall()}
    if "color" not in cols:
        conn.execute("ALTER TABLE focus_app_usage ADD COLUMN color TEXT NOT NULL DEFAULT '#38bdf8'")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS daily_app_usage (
            local_date TEXT NOT NULL,
            app_name TEXT NOT NULL,
            display_name TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'other',
            color TEXT NOT NULL DEFAULT '#38bdf8',
            seconds_spent INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL,
            PRIMARY KEY (local_date, app_name)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS productivity_meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
    """)

    now_ts = time.time()
    conn.execute(
        """
        INSERT OR IGNORE INTO active_timer (
            id, label, mode, profile, total_seconds, paused_remaining_seconds, updated_at
        ) VALUES (1, 'Focus Session', 'selection', 'deep', 1500, 1500, ?)
        """,
        (now_ts,),
    )
    seeded = conn.execute("SELECT value FROM productivity_meta WHERE key = 'presets_seeded'").fetchone()
    if not seeded:
        for pid, name, secs, ptype in DEFAULT_PRESETS:
            conn.execute(
                "INSERT OR IGNORE INTO timer_presets (id, name, seconds, type, is_custom, created_at) VALUES (?, ?, ?, ?, 0, ?)",
                (pid, name, secs, ptype, now_ts),
            )
        conn.execute("INSERT OR REPLACE INTO productivity_meta (key, value) VALUES ('presets_seeded', '1')")
    return conn


def _local_date_str(epoch_ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(epoch_ts if epoch_ts is not None else time.time()).astimezone()
    return dt.strftime("%Y-%m-%d")


def _emit_timer_finished_notification(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    from app.productivity.notifications_store import create_notification

    label = str(row["label"] or "Focus Session")
    mins = max(1, int(round(int(row["total_seconds"] or 0) / 60)))
    create_notification(
        kind="timer",
        title=f"Focus session ended: {label}",
        body=f"{mins}m {str(row['profile'] or 'deep')} session completed.",
        action_tab="focus",
        conn=conn,
    )


def _wake_scheduler() -> None:
    from app.productivity.notifications_store import wake_scheduler

    wake_scheduler()


def _reconcile_timer(conn: sqlite3.Connection, now_ts: float | None = None) -> sqlite3.Row:
    now = time.time() if now_ts is None else now_ts
    row = conn.execute("SELECT * FROM active_timer WHERE id = 1").fetchone()
    if row["mode"] == "running" and float(row["ends_at"] or 0) > 0 and now >= float(row["ends_at"]):
        if not int(row["session_recorded"] or 0):
            completed_ts = float(row["ends_at"])
            conn.execute(
                """
                INSERT INTO focus_sessions (
                    id, label, duration_seconds, profile, break_count, total_break_seconds, completed_at, local_date
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"sess-{uuid4().hex[:12]}",
                    str(row["label"] or "Focus Session"),
                    int(row["total_seconds"] or 0),
                    str(row["profile"] or "deep"),
                    int(row["break_count"] or 0),
                    int(row["total_break_seconds"] or 0),
                    completed_ts,
                    _local_date_str(completed_ts),
                ),
            )
            _emit_timer_finished_notification(conn, row)
        conn.execute(
            """
            UPDATE active_timer
            SET mode = 'finished', paused_remaining_seconds = 0, session_recorded = 1, updated_at = ?
            WHERE id = 1
            """,
            (now,),
        )
        row = conn.execute("SELECT * FROM active_timer WHERE id = 1").fetchone()
    return row


def _serialize_timer(row: sqlite3.Row, now_ts: float | None = None) -> dict[str, Any]:
    now = time.time() if now_ts is None else now_ts
    mode = str(row["mode"])
    total_sec = int(row["total_seconds"])
    if mode == "running":
        remaining = max(0, int(round(float(row["ends_at"]) - now)))
    elif mode == "finished":
        remaining = 0
    else:
        remaining = max(0, int(row["paused_remaining_seconds"]))
    return {
        "label": str(row["label"] or "Focus Session"),
        "mode": mode,
        "profile": str(row["profile"] or "deep"),
        "total_seconds": total_sec,
        "remaining_seconds": remaining,
        "ends_at": float(row["ends_at"] or 0),
        "break_count": int(row["break_count"] or 0),
        "total_break_seconds": int(row["total_break_seconds"] or 0),
        "updated_at": float(row["updated_at"] or now),
    }


def get_timer_state() -> dict[str, Any]:
    now = time.time()
    with _connect() as conn:
        row = _reconcile_timer(conn, now)
        return _serialize_timer(row, now)


def start_timer(duration_seconds: int | None = None, label: str | None = None, profile: str | None = None) -> dict[str, Any]:
    now = time.time()
    with _connect() as conn:
        current = _reconcile_timer(conn, now)
        secs = int(duration_seconds) if duration_seconds and duration_seconds > 0 else int(current["total_seconds"] or 1500)
        secs = max(1, min(24 * 3600, secs))
        next_label = (label or "").strip() or str(current["label"] or "Focus Session")
        next_profile = profile if profile in {"deep", "casual"} else str(current["profile"] or "deep")
        ends_at = now + secs
        conn.execute(
            """
            UPDATE active_timer
            SET label = ?, mode = 'running', profile = ?, total_seconds = ?,
                paused_remaining_seconds = ?, started_at = ?, ends_at = ?,
                pause_started_at = 0, break_count = 0, total_break_seconds = 0,
                session_recorded = 0, updated_at = ?
            WHERE id = 1
            """,
            (next_label, next_profile, secs, secs, now, ends_at, now),
        )
        row = conn.execute("SELECT * FROM active_timer WHERE id = 1").fetchone()
        serialized = _serialize_timer(row, now)
    _wake_scheduler()
    return serialized


def pause_timer() -> dict[str, Any]:
    now = time.time()
    with _connect() as conn:
        row = _reconcile_timer(conn, now)
        if row["mode"] != "running":
            return _serialize_timer(row, now)
        remaining = max(1, int(round(float(row["ends_at"]) - now)))
        conn.execute(
            """
            UPDATE active_timer
            SET mode = 'paused', paused_remaining_seconds = ?, pause_started_at = ?, updated_at = ?
            WHERE id = 1
            """,
            (remaining, now, now),
        )
        updated = conn.execute("SELECT * FROM active_timer WHERE id = 1").fetchone()
        return _serialize_timer(updated, now)


def resume_timer() -> dict[str, Any]:
    now = time.time()
    restart_args: tuple[int, str] | None = None
    with _connect() as conn:
        row = _reconcile_timer(conn, now)
        if row["mode"] == "running":
            return _serialize_timer(row, now)
        if row["mode"] == "finished":
            restart_args = (max(1, int(row["total_seconds"] or 1500)), str(row["label"] or "Focus Session"))
        else:
            rem = max(1, int(row["paused_remaining_seconds"] or row["total_seconds"] or 1500))
            extra_breaks = int(row["break_count"] or 0)
            extra_break_secs = int(row["total_break_seconds"] or 0)
            if row["mode"] == "paused" and float(row["pause_started_at"] or 0) > 0:
                pause_dur = int(round(now - float(row["pause_started_at"])))
                if pause_dur > 15:
                    extra_breaks += 1
                    extra_break_secs += pause_dur

            conn.execute(
                """
                UPDATE active_timer
                SET mode = 'running', ends_at = ?, pause_started_at = 0,
                    break_count = ?, total_break_seconds = ?, session_recorded = 0, updated_at = ?
                WHERE id = 1
                """,
                (now + rem, extra_breaks, extra_break_secs, now),
            )
            updated = conn.execute("SELECT * FROM active_timer WHERE id = 1").fetchone()
            serialized = _serialize_timer(updated, now)
        _wake_scheduler()
        return serialized

    return start_timer(duration_seconds=restart_args[0], label=restart_args[1])


def reset_timer() -> dict[str, Any]:
    now = time.time()
    with _connect() as conn:
        row = _reconcile_timer(conn, now)
        secs = max(1, int(row["total_seconds"] or 1500))
        conn.execute(
            """
            UPDATE active_timer
            SET mode = 'selection', paused_remaining_seconds = ?, started_at = 0, ends_at = 0,
                pause_started_at = 0, break_count = 0, total_break_seconds = 0,
                session_recorded = 0, updated_at = ?
            WHERE id = 1
            """,
            (secs, now),
        )
        updated = conn.execute("SELECT * FROM active_timer WHERE id = 1").fetchone()
        return _serialize_timer(updated, now)


def add_timer_seconds(delta_seconds: int) -> dict[str, Any]:
    now = time.time()
    with _connect() as conn:
        row = _reconcile_timer(conn, now)
        mode = str(row["mode"])
        new_total = max(1, min(24 * 3600, int(row["total_seconds"]) + int(delta_seconds)))
        if mode == "running":
            cur_rem = max(0, int(round(float(row["ends_at"]) - now)))
            new_rem = max(1, min(24 * 3600, cur_rem + int(delta_seconds)))
            conn.execute(
                "UPDATE active_timer SET total_seconds = ?, ends_at = ?, updated_at = ? WHERE id = 1",
                (new_total, now + new_rem, now),
            )
        else:
            cur_rem = int(row["paused_remaining_seconds"] or row["total_seconds"])
            new_rem = max(1, min(24 * 3600, cur_rem + int(delta_seconds)))
            conn.execute(
                "UPDATE active_timer SET total_seconds = ?, paused_remaining_seconds = ?, updated_at = ? WHERE id = 1",
                (new_total, new_rem, now),
            )
        updated = conn.execute("SELECT * FROM active_timer WHERE id = 1").fetchone()
        return _serialize_timer(updated, now)


def set_timer_duration(seconds: int, label: str | None = None) -> dict[str, Any]:
    now = time.time()
    secs = max(1, min(24 * 3600, int(seconds)))
    with _connect() as conn:
        row = _reconcile_timer(conn, now)
        next_label = (label or "").strip() or str(row["label"] or "Focus Session")
        conn.execute(
            """
            UPDATE active_timer
            SET label = ?, mode = 'selection', total_seconds = ?, paused_remaining_seconds = ?,
                started_at = 0, ends_at = 0, pause_started_at = 0, session_recorded = 0, updated_at = ?
            WHERE id = 1
            """,
            (next_label, secs, secs, now),
        )
        updated = conn.execute("SELECT * FROM active_timer WHERE id = 1").fetchone()
        return _serialize_timer(updated, now)


def set_timer_profile(profile: str) -> dict[str, Any]:
    clean = "casual" if profile == "casual" else "deep"
    now = time.time()
    with _connect() as conn:
        _reconcile_timer(conn, now)
        conn.execute("UPDATE active_timer SET profile = ?, updated_at = ? WHERE id = 1", (clean, now))
        updated = conn.execute("SELECT * FROM active_timer WHERE id = 1").fetchone()
        return _serialize_timer(updated, now)


def set_timer_label(label: str | None = None) -> dict[str, Any]:
    """Update active_timer label without resetting a running or paused timer."""
    clean_label = (label or "").strip()[:120] or "Focus Session"
    now = time.time()
    with _connect() as conn:
        _reconcile_timer(conn, now)
        conn.execute("UPDATE active_timer SET label = ?, updated_at = ? WHERE id = 1", (clean_label, now))
        updated = conn.execute("SELECT * FROM active_timer WHERE id = 1").fetchone()
        return _serialize_timer(updated, now)


def list_presets() -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute("SELECT id, name, seconds, type, is_custom FROM timer_presets ORDER BY created_at ASC").fetchall()
        return [
            {
                "id": str(r["id"]),
                "name": str(r["name"]),
                "seconds": int(r["seconds"]),
                "type": str(r["type"]),
                "isCustom": bool(r["is_custom"]),
            }
            for r in rows
        ]


def create_preset(name: str, seconds: int, preset_type: str = "focus") -> dict[str, Any]:
    clean_name = (name or "").strip()[:80] or f"Focus {max(1, round(seconds / 60))}m"
    secs = max(1, min(24 * 3600, int(seconds)))
    pid = f"p-{uuid4().hex[:10]}"
    now = time.time()
    with _connect() as conn:
        conn.execute(
            "INSERT INTO timer_presets (id, name, seconds, type, is_custom, created_at) VALUES (?, ?, ?, ?, 1, ?)",
            (pid, clean_name, secs, "break" if preset_type == "break" else "focus", now),
        )
    return {"id": pid, "name": clean_name, "seconds": secs, "type": "focus", "isCustom": True}


def delete_preset(preset_id: str) -> bool:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM timer_presets WHERE id = ?", (preset_id,))
        return cur.rowcount > 0


def record_app_usage_tick(
    app_name: str,
    display_name: str,
    category: str = "other",
    seconds_delta: int = 5,
    color: str = "#38bdf8",
    local_date: str | None = None,
) -> None:
    clean_key = (app_name or "").strip().lower()
    if not clean_key:
        return
    now = time.time()
    delta = max(1, int(seconds_delta))
    day_str = local_date or _local_date_str(now)
    clean_color = (color or "#38bdf8").strip()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO focus_app_usage (app_name, display_name, category, color, seconds_spent, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(app_name) DO UPDATE SET
                display_name = excluded.display_name,
                category = excluded.category,
                color = excluded.color,
                seconds_spent = focus_app_usage.seconds_spent + excluded.seconds_spent,
                updated_at = excluded.updated_at
            """,
            (clean_key, display_name, category, clean_color, delta, now),
        )
        conn.execute(
            """
            INSERT INTO daily_app_usage (local_date, app_name, display_name, category, color, seconds_spent, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(local_date, app_name) DO UPDATE SET
                display_name = excluded.display_name,
                category = excluded.category,
                color = excluded.color,
                seconds_spent = daily_app_usage.seconds_spent + excluded.seconds_spent,
                updated_at = excluded.updated_at
            """,
            (day_str, clean_key, display_name, category, clean_color, delta, now),
        )


def _format_duration_short(total_seconds: int) -> str:
    if total_seconds < 60:
        return f"{total_seconds}s"
    mins = total_seconds // 60
    hrs = mins // 60
    rem_mins = mins % 60
    if hrs > 0:
        return f"{hrs}h {rem_mins}m"
    return f"{mins}m"


def get_top_app_usage(limit: int = 8) -> list[dict[str, Any]]:
    with _connect() as conn:
        total_row = conn.execute("SELECT COALESCE(SUM(seconds_spent), 0) AS total_s FROM focus_app_usage").fetchone()
        total_sec = int(total_row["total_s"] or 0)
        rows = conn.execute(
            "SELECT app_name, display_name, category, color, seconds_spent FROM focus_app_usage ORDER BY seconds_spent DESC LIMIT ?",
            (limit,),
        ).fetchall()
        results = []
        for r in rows:
            sec = int(r["seconds_spent"] or 0)
            pct = round((sec / total_sec) * 100) if total_sec > 0 else 0
            results.append(
                {
                    "id": str(r["app_name"]),
                    "name": str(r["display_name"]),
                    "timeSpent": _format_duration_short(sec),
                    "secondsSpent": sec,
                    "percentage": pct,
                    "category": str(r["category"] or "other"),
                    "color": str(r["color"] or "#38bdf8"),
                }
            )
        return results


def get_timer_analytics() -> dict[str, Any]:
    today_dt = datetime.now().astimezone().date()
    dates = [today_dt - timedelta(days=i) for i in range(6, -1, -1)]
    with _connect() as conn:
        _reconcile_timer(conn)
        day_rows = conn.execute(
            "SELECT local_date, COALESCE(SUM(duration_seconds), 0) AS sec FROM focus_sessions GROUP BY local_date"
        ).fetchall()
        by_date = {str(r["local_date"]): int(r["sec"] or 0) for r in day_rows}

        app_day_rows = conn.execute(
            """
            SELECT local_date, app_name, display_name, color, seconds_spent
            FROM daily_app_usage
            ORDER BY seconds_spent DESC
            """
        ).fetchall()
        apps_by_date: dict[str, list[dict[str, Any]]] = {}
        app_totals_by_date: dict[str, int] = {}
        for r in app_day_rows:
            dt_str = str(r["local_date"])
            sec = int(r["seconds_spent"] or 0)
            if sec <= 0:
                continue
            app_totals_by_date[dt_str] = app_totals_by_date.get(dt_str, 0) + sec
            apps_by_date.setdefault(dt_str, []).append(
                {
                    "id": str(r["app_name"]),
                    "name": str(r["display_name"]),
                    "color": str(r["color"] or "#38bdf8"),
                    "secondsSpent": sec,
                    "timeSpent": _format_duration_short(sec),
                }
            )

        totals_row = conn.execute(
            """
            SELECT
                COUNT(*) AS sessions_done,
                COALESCE(SUM(duration_seconds), 0) AS total_focus_sec,
                COALESCE(SUM(break_count), 0) AS total_breaks,
                COALESCE(SUM(total_break_seconds), 0) AS total_break_sec
            FROM focus_sessions
            """
        ).fetchone()

    combined_sec_by_date = {
        d.strftime("%Y-%m-%d"): max(
            by_date.get(d.strftime("%Y-%m-%d"), 0),
            app_totals_by_date.get(d.strftime("%Y-%m-%d"), 0),
        )
        for d in dates
    }
    raw_hours = [round(combined_sec_by_date[d.strftime("%Y-%m-%d")] / 3600.0, 4) for d in dates]
    max_h = max(raw_hours) if raw_hours else 0.0
    weekly = []
    for d, h in zip(dates, raw_hours):
        d_str = d.strftime("%Y-%m-%d")
        day_total_sec = combined_sec_by_date[d_str]
        segments = list(apps_by_date.get(d_str, []))
        attributed_sec = sum(s["secondsSpent"] for s in segments)
        if day_total_sec > attributed_sec:
            unattr = day_total_sec - attributed_sec
            segments.append(
                {
                    "id": "focus",
                    "name": "Focus Session",
                    "color": "#22d3ee",
                    "secondsSpent": unattr,
                    "timeSpent": _format_duration_short(unattr),
                }
            )
        for seg in segments:
            seg["share"] = round((seg["secondsSpent"] / day_total_sec) * 100, 1) if day_total_sec > 0 else 0

        weekly.append(
            {
                "day": d.strftime("%a"),
                "date": d_str,
                "hours": round(h, 2),
                "minutes": round(day_total_sec / 60),
                "isPeak": bool(max_h > 0 and h == max_h),
                "apps": segments,
            }
        )
    daily_avg = round(sum(raw_hours) / 7.0, 1)

    active_dates = {dt for dt, sec in by_date.items() if sec > 0} | {dt for dt, sec in app_totals_by_date.items() if sec > 0}
    streak = 0
    cursor = today_dt
    if cursor.strftime("%Y-%m-%d") not in active_dates:
        cursor = today_dt - timedelta(days=1)
    while cursor.strftime("%Y-%m-%d") in active_dates:
        streak += 1
        cursor -= timedelta(days=1)

    return {
        "weeklyMetrics": weekly,
        "dailyAvgHours": daily_avg,
        "completedSessions": int(totals_row["sessions_done"] or 0),
        "totalFocusMinutes": int(round((totals_row["total_focus_sec"] or 0) / 60)),
        "breakCount": int(totals_row["total_breaks"] or 0),
        "totalBreakMinutes": int(round((totals_row["total_break_sec"] or 0) / 60)),
        "streakDays": streak,
    }


def get_full_productivity_snapshot() -> dict[str, Any]:
    return {
        "timer": get_timer_state(),
        "presets": list_presets(),
        "analytics": get_timer_analytics(),
        "appUsage": get_top_app_usage(limit=8),
    }
