import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.productivity import app_tracker, notifications_store, planner_store, store
from app.productivity.notifications_router import router as notifications_router


def _isolate(monkeypatch, tmp_path: Path) -> Path:
    db_path = tmp_path / "productivity.db"
    monkeypatch.setattr(store, "DB_PATH", db_path)
    planner_store._PENDING_ALERTS.clear()
    notifications_store.notification_hub._subscribers.clear()
    notifications_store.notification_hub._last_rowid = 0
    return db_path


def test_timer_completion_and_due_reminder_emit_persistent_notifications(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)

    app = FastAPI()
    app.include_router(notifications_router)
    client = TestClient(app)

    # 1. Start and expire a focus timer -> emits exactly one 'timer' notification
    store.start_timer(duration_seconds=120, label="Notification Test Sprint")
    with store._connect() as conn:
        conn.execute("UPDATE active_timer SET ends_at = ? WHERE id = 1", (time.time() - 2,))
    state = store.get_timer_state()
    assert state["mode"] == "finished"
    # Second read does not duplicate notification
    store.get_timer_state()

    # 2. Due reminder creates one 'reminder' notification linked to task id
    task = planner_store.create_task("Ping Ansh", due_date="today", due_time="10:00")
    past_iso = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    with planner_store._connect() as conn:
        conn.execute("UPDATE tasks SET remind_at = ? WHERE id = ?", (past_iso, task["id"]))
    planner_store.pop_due_reminders()

    snap = client.get("/notifications").json()
    assert snap["unreadCount"] == 2
    kinds = {n["kind"]: n for n in snap["notifications"]}
    assert "timer" in kinds
    assert "Notification Test Sprint" in kinds["timer"]["title"]
    assert kinds["timer"]["actionTab"] == "focus"
    assert "reminder" in kinds
    assert kinds["reminder"]["refId"] == task["id"]
    assert kinds["reminder"]["actionTab"] == "tasks"

    # 3. Mark one read, then mark all read, then clear
    rid = kinds["reminder"]["id"]
    after_one = client.post(f"/notifications/{rid}/read").json()
    assert after_one["unreadCount"] == 1

    after_all = client.post("/notifications/read-all").json()
    assert after_all["unreadCount"] == 0

    deleted = client.delete(f"/notifications/{rid}").json()
    assert len(deleted["notifications"]) == 1

    cleared = client.delete("/notifications").json()
    assert cleared["notifications"] == []
    assert cleared["unreadCount"] == 0


def test_dnd_persistence_hub_dedup_and_clock_wakeup(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)

    app = FastAPI()
    app.include_router(notifications_router)
    client = TestClient(app)

    q = notifications_store.notification_hub.subscribe()
    try:
        resp = client.post("/notifications/dnd", json={"enabled": True})
        assert resp.status_code == 200
        data = resp.json()
        assert data["dndEnabled"] is True
        assert data["notification"]["kind"] == "system"
        assert data["notification"]["bypassDnd"] is True

        # Hub queue received exactly 1 event; second flush pushes nothing
        assert q.qsize() == 1
        evt = q.get_nowait()
        assert evt["dndEnabled"] is True
        assert "enabled" in evt["notification"]["title"].lower()
        assert notifications_store.notification_hub.flush_from_db() == []
    finally:
        notifications_store.notification_hub.unsubscribe(q)

    # Clock wakeup clamps to upcoming 1.5s timer deadline
    store.start_timer(duration_seconds=2, label="Short Deadline")
    sleep_secs = app_tracker.get_next_wakeup_seconds(max_interval=5.0)
    assert 0.05 <= sleep_secs <= 2.1
