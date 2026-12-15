import asyncio
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent import graph as agent_graph
from app.agent import tools as agent_tools
from app.agent.laya_router import classify_intent
from app.mcp_servers import client_manager as cm_mod
from app.mcp_servers.calendar import tools as cal_tools
from app.mcp_servers.client_manager import BACKEND_DIR, McpClientManager, McpServerConfig
from app.productivity import planner_store, store
from app.productivity.calendar_router import router as calendar_router


def _isolate_calendar(monkeypatch, tmp_path: Path) -> Path:
    db_path = tmp_path / "productivity.db"
    monkeypatch.setattr(store, "DB_PATH", db_path)
    return db_path


def test_calendar_events_crud_and_unified_tasks_month_view(monkeypatch, tmp_path: Path):
    _isolate_calendar(monkeypatch, tmp_path)

    app = FastAPI()
    app.include_router(calendar_router)
    client = TestClient(app)

    today_str = datetime.now().astimezone().strftime("%Y-%m-%d")
    month_key = today_str[:7]

    # Add a task due today via shared planner_store -> appears automatically in GET /calendar
    planner_store.create_task("Review circuit schematic", due_date=today_str, due_time="17:00", origin="notion")

    created = client.post(
        "/calendar/events",
        json={
            "title": "Robotics Demo Sync",
            "event_date": today_str,
            "start_time": "2pm",
            "end_time": "3pm",
            "color": "#3b82f6",
            "origin": "google",
        },
    )
    assert created.status_code == 200
    ev = created.json()["event"]
    assert ev["startTime"] == "14:00"
    assert ev["endTime"] == "15:00"
    assert ev["origin"] == "google"
    assert ev["syncStatus"] == "pending_push"
    assert len(created.json()["events"]) == 1
    assert any(t["title"] == "Review circuit schematic" for t in created.json()["tasks"])

    patched = client.patch(
        f"/calendar/events/{ev['id']}",
        json={"title": "Final Hardware Demo", "start_time": "16:00", "end_time": "17:00"},
    )
    assert patched.status_code == 200
    assert patched.json()["event"]["title"] == "Final Hardware Demo"
    assert patched.json()["event"]["startTime"] == "16:00"

    deleted = client.delete(f"/calendar/events/{ev['id']}?month={month_key}").json()
    assert deleted["deleted"] is True
    assert deleted["events"] == []
    assert len(deleted["tasks"]) == 1


def test_calendar_mcp_tools_routing_and_stdio_discovery(monkeypatch, tmp_path: Path):
    _isolate_calendar(monkeypatch, tmp_path)
    planner_store.create_task("Test MQTT payload", due_date="today", due_time="19:00")

    msg = cal_tools.calendar_manage(
        "create",
        "Standup Meeting",
        event_date="today",
        start_time="10am",
        end_time="10:30",
        target="google",
    )
    assert "Standup Meeting" in msg and "10:00-10:30" in msg and "google sync" in msg

    listed = cal_tools.calendar_list("today")
    assert "Standup Meeting" in listed
    assert "Test MQTT payload" in listed

    assert classify_intent("what's on my calendar today")["action_type"] == "action"
    assert classify_intent("schedule a meeting for tomorrow at 3pm")["action_type"] == "action"
    scoped = {t["name"] for t in agent_graph.scope_tools_for_query("check my calendar this week", agent_tools.TOOL_DEFINITIONS)}
    assert {"calendar_manage", "calendar_list", "task_list"} == scoped

    async def _run_calendar_roundtrip():
        mgr = McpClientManager(
            servers=[
                McpServerConfig(
                    name="calendar",
                    module="app.mcp_servers.calendar.server",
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
            assert statuses == {"calendar": True}
            tools_set = set(mgr.get_status()["tools"])
            assert {"calendar_manage", "calendar_list"}.issubset(tools_set)

            static_cal = {t["name"]: t for t in agent_tools.TOOL_DEFINITIONS if t["name"] in {"calendar_manage", "calendar_list"}}
            live_cal = {t["name"]: t for t in mgr.get_discovered_definitions() if t["name"] in {"calendar_manage", "calendar_list"}}
            assert static_cal == live_cal
            assert "calendar_list" in agent_graph.OBSERVATION_TOOLS
            assert "calendar_manage" in agent_graph.MUTATION_TOOLS
        finally:
            await mgr.close_all()

    asyncio.run(_run_calendar_roundtrip())
