import asyncio
import sqlite3
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent import graph as agent_graph
from app.agent import tools as agent_tools
from app.agent.laya_router import classify_intent
from app.mcp_servers import client_manager as cm_mod
from app.mcp_servers.client_manager import BACKEND_DIR, McpClientManager, McpServerConfig
from app.mcp_servers.timer import tools as timer_tools
from app.productivity import app_tracker, store
from app.productivity.router import router as timers_router


def _isolate_productivity(monkeypatch, tmp_path: Path) -> Path:
    db_path = tmp_path / "productivity.db"
    monkeypatch.setattr(store, "DB_PATH", db_path)
    return db_path


def test_single_timer_invariant_and_completion_analytics(monkeypatch, tmp_path: Path):
    db_path = _isolate_productivity(monkeypatch, tmp_path)

    app = FastAPI()
    app.include_router(timers_router)
    client = TestClient(app)

    # Start first timer (300s) -> only 1 row exists in active_timer
    resp1 = client.post("/timers/start", json={"duration_seconds": 300, "label": "Deep Refactor"})
    assert resp1.status_code == 200
    snap1 = resp1.json()
    assert snap1["timer"]["mode"] == "running"
    assert snap1["timer"]["label"] == "Deep Refactor"
    assert len(snap1["presets"]) == 4

    # Replace active timer with a second timer -> strictly 1 row in active_timer table
    resp2 = client.post("/timers/start", json={"duration_seconds": 120, "label": "Bug Triage"})
    assert resp2.status_code == 200
    assert resp2.json()["timer"]["label"] == "Bug Triage"
    with sqlite3.connect(str(db_path)) as conn:
        count = conn.execute("SELECT COUNT(*) FROM active_timer").fetchone()[0]
    assert count == 1

    # Pause & resume adds break stats when pause > 15s
    client.post("/timers/pause")
    with store._connect() as conn:
        conn.execute("UPDATE active_timer SET pause_started_at = ? WHERE id = 1", (time.time() - 35,))
    resumed = client.post("/timers/resume").json()
    assert resumed["timer"]["mode"] == "running"
    assert resumed["timer"]["break_count"] == 1
    assert resumed["timer"]["total_break_seconds"] >= 35

    # Simulate natural expiration -> reconciles to finished and logs real focus_session once
    with store._connect() as conn:
        conn.execute("UPDATE active_timer SET ends_at = ? WHERE id = 1", (time.time() - 2,))
    snap_done = client.get("/timers/state").json()
    assert snap_done["timer"]["mode"] == "finished"
    assert snap_done["analytics"]["completedSessions"] == 1
    assert snap_done["analytics"]["totalFocusMinutes"] == 2
    assert snap_done["analytics"]["streakDays"] == 1
    assert any(m["isPeak"] for m in snap_done["analytics"]["weeklyMetrics"])

    # Re-reading does not double-record completed session
    snap_done_2 = client.get("/timers/state").json()
    assert snap_done_2["analytics"]["completedSessions"] == 1


def test_presets_crud_and_privacy_app_usage(monkeypatch, tmp_path: Path):
    _isolate_productivity(monkeypatch, tmp_path)

    app = FastAPI()
    app.include_router(timers_router)
    client = TestClient(app)

    created = client.post("/timers/presets", json={"name": "Sprint 40", "seconds": 2400}).json()
    pid = created["preset"]["id"]
    assert any(p["name"] == "Sprint 40" for p in created["presets"])

    deleted = client.delete(f"/timers/presets/{pid}").json()
    assert deleted["deleted"] is True
    assert not any(p["id"] == pid for p in deleted["presets"])

    # Executable + safe in-memory browser site allowlist classification
    assert app_tracker.classify_executable("Code.exe") == ("code.exe", "Visual Studio Code", "editor", "#007ACC")
    assert app_tracker.classify_executable("chrome.exe", "Lo-fi Beats - YouTube - Google Chrome") == (
        "youtube",
        "YouTube",
        "media",
        "#FF0000",
    )
    assert app_tracker.classify_executable("LockApp.exe") is None

    store.record_app_usage_tick("code.exe", "Visual Studio Code", "editor", seconds_delta=125, color="#007ACC")
    store.record_app_usage_tick("youtube", "YouTube", "media", seconds_delta=35, color="#FF0000")
    snap = client.get("/timers/state").json()
    assert snap["appUsage"][0]["name"] == "Visual Studio Code"
    assert snap["appUsage"][0]["color"] == "#007ACC"
    assert snap["appUsage"][0]["timeSpent"] == "2m"
    today_entry = snap["analytics"]["weeklyMetrics"][-1]
    assert any(seg["name"] == "YouTube" and seg["color"] == "#FF0000" for seg in today_entry["apps"])


def test_timer_mcp_tools_routing_and_stdio_discovery(monkeypatch, tmp_path: Path):
    _isolate_productivity(monkeypatch, tmp_path)

    start_msg = timer_tools.timer_control("start", duration_minutes=15, label="MCP Prep")
    assert "15m" in start_msg and "MCP Prep" in start_msg

    status_msg = timer_tools.timer_status()
    assert "MCP Prep" in status_msg and "running" in status_msg

    pause_msg = timer_tools.timer_control("pause")
    assert "Paused timer 'MCP Prep'" in pause_msg

    assert classify_intent("pause my timer")["action_type"] == "action"
    assert classify_intent("how much time is left on my timer")["action_type"] == "action"
    scoped = {t["name"] for t in agent_graph.scope_tools_for_query("set a 10 minute timer", agent_tools.TOOL_DEFINITIONS)}
    assert scoped == {"timer_control", "timer_status"}

    async def _run_timer_roundtrip():
        mgr = McpClientManager(
            servers=[
                McpServerConfig(
                    name="timer",
                    module="app.mcp_servers.timer.server",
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
            assert statuses == {"timer": True}
            tools_set = set(mgr.get_status()["tools"])
            assert {"timer_control", "timer_status"}.issubset(tools_set)

            static_tm = {t["name"]: t for t in agent_tools.TOOL_DEFINITIONS if t["name"] in {"timer_control", "timer_status"}}
            live_tm = {t["name"]: t for t in mgr.get_discovered_definitions() if t["name"] in {"timer_control", "timer_status"}}
            assert static_tm == live_tm
            assert "timer_status" in agent_graph.OBSERVATION_TOOLS
            assert "timer_control" in agent_graph.MUTATION_TOOLS
        finally:
            await mgr.close_all()

    asyncio.run(_run_timer_roundtrip())


def test_clear_session_label_preserves_running_timer(monkeypatch, tmp_path: Path):
    _isolate_productivity(monkeypatch, tmp_path)

    app = FastAPI()
    app.include_router(timers_router)
    client = TestClient(app)

    started = client.post("/timers/start", json={"duration_seconds": 900, "label": "Call Ansh Mahajan"}).json()
    assert started["timer"]["mode"] == "running"
    assert started["timer"]["label"] == "Call Ansh Mahajan"

    cleared = client.post("/timers/label", json={"label": "Focus Session"}).json()
    assert cleared["timer"]["mode"] == "running"
    assert cleared["timer"]["label"] == "Focus Session"
    assert cleared["timer"]["remaining_seconds"] > 890

    fetched = client.get("/timers/state").json()
    assert fetched["timer"]["label"] == "Focus Session"


def test_get_current_time_tool_and_routing():
    clock_text = timer_tools.get_current_time()
    assert clock_text.startswith("It's ")
    assert ("AM" in clock_text or "PM" in clock_text)

    assert classify_intent("what is the current time")["action_type"] == "action"
    assert classify_intent("what time is it right now")["action_type"] == "action"
    scoped = {
        t["name"]
        for t in agent_graph.scope_tools_for_query("what is the current time", agent_tools.TOOL_DEFINITIONS)
    }
    assert scoped == {"get_current_time", "timer_status"}
    assert "get_current_time" in agent_graph.MUTATION_TOOLS


