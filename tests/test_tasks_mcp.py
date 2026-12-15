import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent import graph as agent_graph
from app.agent import tools as agent_tools
from app.agent.laya_router import classify_intent
from app.mcp_servers import client_manager as cm_mod
from app.mcp_servers.client_manager import BACKEND_DIR, McpClientManager, McpServerConfig
from app.mcp_servers.tasks_reminders import tools as task_tools
from app.productivity import planner_store, store
from app.productivity.tasks_router import router as tasks_router


def _isolate_planner(monkeypatch, tmp_path: Path) -> Path:
    db_path = tmp_path / "productivity.db"
    monkeypatch.setattr(store, "DB_PATH", db_path)
    planner_store._PENDING_ALERTS.clear()
    return db_path


def test_tasks_crud_and_sync_metadata(monkeypatch, tmp_path: Path):
    _isolate_planner(monkeypatch, tmp_path)

    app = FastAPI()
    app.include_router(tasks_router)
    client = TestClient(app)

    # Create a Google-synced task scheduled for today 3pm
    created = client.post(
        "/tasks",
        json={
            "title": "Bench test ESP32 servos",
            "due_date": "today",
            "due_time": "3pm",
            "priority": "urgent",
            "category": "robotics",
            "origin": "google",
        },
    )
    assert created.status_code == 200
    t = created.json()["task"]
    assert t["title"] == "Bench test ESP32 servos"
    assert t["dueTime"] == "15:00"
    assert t["origin"] == "google"
    assert t["syncStatus"] == "pending_push"
    assert created.json()["counts"]["today"] == 1

    # Update inline via PATCH
    patched = client.patch(
        f"/tasks/{t['id']}",
        json={"title": "Wire ESP32 PCA9685", "origin": "notion", "priority": "high"},
    )
    assert patched.status_code == 200
    u = patched.json()["task"]
    assert u["title"] == "Wire ESP32 PCA9685"
    assert u["origin"] == "notion"
    assert u["priority"] == "high"
    assert u["syncStatus"] == "pending_push"

    # Toggle done -> moves out of today/active counts into completed
    toggled = client.post(f"/tasks/{t['id']}/toggle").json()
    assert toggled["task"]["done"] is True
    assert toggled["counts"]["completed"] == 1
    assert toggled["counts"]["active"] == 0

    # Delete cleanly
    deleted = client.delete(f"/tasks/{t['id']}").json()
    assert deleted["deleted"] is True
    assert deleted["counts"]["all"] == 0


def test_due_reminder_alert_fires_once(monkeypatch, tmp_path: Path):
    _isolate_planner(monkeypatch, tmp_path)
    app = FastAPI()
    app.include_router(tasks_router)
    client = TestClient(app)

    t = planner_store.create_task("Call Ansh", due_date="today", due_time="10:00")
    past_iso = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    with planner_store._connect() as conn:
        conn.execute("UPDATE tasks SET remind_at = ? WHERE id = ?", (past_iso, t["id"]))

    alerts1 = client.get("/tasks/alerts").json()["alerts"]
    assert len(alerts1) == 1
    assert alerts1[0]["title"] == "Call Ansh"

    # Already marked notified -> second poll returns empty
    alerts2 = client.get("/tasks/alerts").json()["alerts"]
    assert alerts2 == []


def test_tasks_mcp_tools_routing_and_stdio_discovery(monkeypatch, tmp_path: Path):
    _isolate_planner(monkeypatch, tmp_path)

    msg = task_tools.task_manage(
        "create",
        "Submit robotics report",
        due_date="tomorrow",
        due_time="18:00",
        priority="high",
        target="notion",
    )
    assert "Submit robotics report" in msg
    assert "notion sync" in msg

    listed = task_tools.task_list("upcoming")
    assert "Submit robotics report" in listed

    done_msg = task_tools.task_manage("complete", "robotics report")
    assert "Marked task 'Submit robotics report' as complete." == done_msg

    assert classify_intent("remind me to deploy backend tomorrow")["action_type"] == "action"
    assert classify_intent("show my tasks for today")["action_type"] == "action"
    scoped = {t["name"] for t in agent_graph.scope_tools_for_query("add a task to fix mqtt", agent_tools.TOOL_DEFINITIONS)}
    assert scoped == {"task_manage", "task_list"}

    async def _run_tasks_roundtrip():
        mgr = McpClientManager(
            servers=[
                McpServerConfig(
                    name="tasks_reminders",
                    module="app.mcp_servers.tasks_reminders.server",
                    cwd=BACKEND_DIR,
                    enabled=True,
                    namespace_prefix=False,
                    call_timeout_seconds=15.0,
                )
            ]
        )
        monkeypatch.setattr(cm_mod, "mcp_manager", mgr)
        try:
            statuses = await mgr.connect_all()
            assert statuses == {"tasks_reminders": True}
            tools_set = set(mgr.get_status()["tools"])
            assert {"task_manage", "task_list"}.issubset(tools_set)

            static_tk = {t["name"]: t for t in agent_tools.TOOL_DEFINITIONS if t["name"] in {"task_manage", "task_list"}}
            live_tk = {t["name"]: t for t in mgr.get_discovered_definitions() if t["name"] in {"task_manage", "task_list"}}
            assert static_tk == live_tk
            assert "task_list" in agent_graph.OBSERVATION_TOOLS
            assert "task_manage" in agent_graph.MUTATION_TOOLS
        finally:
            await mgr.close_all()

    asyncio.run(_run_tasks_roundtrip())


def test_task_relative_delay_coercion_and_followup_routing(monkeypatch, tmp_path: Path):
    _isolate_planner(monkeypatch, tmp_path)

    # Coerce natural aliases ("reminder", "delay_minutes", "time") into canonical task_manage args
    cleaned, err = agent_graph.coerce_and_validate_tool_args(
        "task_manage",
        {"action": "create", "reminder": "Call Ansh about project report", "delay_minutes": "1"},
    )
    assert err is None
    assert cleaned["title"] == "Call Ansh about project report"
    assert cleaned["in_minutes"] == 1

    # Creating with in_minutes=1 sets dueDate + dueTime + UTC remind_at
    msg = task_tools.task_manage(**cleaned)
    assert "Created task 'Call Ansh about project report'" in msg
    listed = planner_store.list_tasks("today")["tasks"]
    assert len(listed) == 1
    assert listed[0]["remindAt"] != ""

    # Relative "in 5 minutes" string also resolves
    t2 = planner_store.create_task("Check oven", due_time="in 5 minutes")
    assert t2["remindAt"] != "" and t2["dueDate"] != ""

    # Trusted recent_actions keeps follow-ups like "Project Report is the title" in tasks scope
    assert (
        agent_graph._is_media_or_volume_followup(
            "Project Report is the title",
            recent_actions=["Task: Create"],
            classification_source="tier2_action_intent_gate",
            laya_speech_score=0.101,
        )
        == "tasks"
    )
    scoped = {
        t["name"]
        for t in agent_graph.scope_tools_for_query(
            "Project Report is the title",
            agent_tools.TOOL_DEFINITIONS,
            recent_actions=["Task: Create"],
        )
    }
    assert scoped == {"task_manage", "task_list"}
