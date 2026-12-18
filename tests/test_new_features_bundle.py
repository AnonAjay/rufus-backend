from pathlib import Path
import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent import router as agent_router
from app.devices import robot_router
from app.mcp_servers.spotify import tools as spotify_tools
from app.mcp_servers.weather import tools as weather_tools
from app.productivity import notifications_store, windows_notifications
from app.realtime import mqtt_client
from app.settings import settings_store


def _isolate(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(settings_store, "DB_PATH", tmp_path / "settings.db")
    monkeypatch.setattr(notifications_store.store, "DB_PATH", tmp_path / "productivity.db")
    mqtt_client._robot_runtime_state.clear()


def test_exclusive_tts_routing_gate_prevents_double_tts(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)

    # Default auto when ESP32 offline -> laptop
    assert robot_router.resolve_tts_routing_target() == "laptop"

    # Enable robot + TTS + MQTT + ESP32 online -> robot ONLY
    settings_store.update_general_settings(robot_enabled=True, robot_tts_enabled=True, tts_output_target="auto")
    monkeypatch.setattr(mqtt_client, "is_mqtt_connected", lambda: True)
    mqtt_client._mark_device_seen("rufus-001", "rufus/rufus-001/status/online", {"online": True})
    assert robot_router.resolve_tts_routing_target() == "robot"

    # Override to laptop_only -> laptop even while ESP32 online
    settings_store.update_general_settings(tts_output_target="laptop_only")
    assert robot_router.resolve_tts_routing_target() == "laptop"

    # Override to robot_only while robot is off -> none (never leaks to laptop)
    settings_store.update_general_settings(robot_enabled=False, tts_output_target="robot_only")
    assert robot_router.resolve_tts_routing_target() == "none"


def test_voice_endpoint_gates_laptop_vs_robot_audio(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)

    app = FastAPI()
    app.include_router(agent_router.router)
    client = TestClient(app)

    async def fake_transcribe(raw: bytes, mime: str) -> str:
        return "Hello Rufus"

    async def fake_run_agent(*args, **kwargs):
        return {"reply": "Hello Pilot", "model_used": "test-model", "action_type": "speech", "confidence": 0.99, "actions": []}

    laptop_synth_calls = []
    robot_tts_calls = []

    async def fake_synth(text: str) -> bytes:
        laptop_synth_calls.append(text)
        return b"RIFFfakewav"

    async def fake_robot_tts(text: str) -> None:
        robot_tts_calls.append(text)

    monkeypatch.setattr(agent_router, "transcribe_audio", fake_transcribe)
    monkeypatch.setattr(agent_router, "run_agent", fake_run_agent)
    monkeypatch.setattr(agent_router, "synthesize_speech", fake_synth)
    monkeypatch.setattr(robot_router, "dispatch_robot_tts_if_enabled", fake_robot_tts)
    monkeypatch.setattr(mqtt_client, "is_mqtt_connected", lambda: True)
    mqtt_client._mark_device_seen("rufus-001", "rufus/rufus-001/status/online", {"online": True})

    # Robot active -> audio_base64 must stay empty while robot receives speech
    settings_store.update_general_settings(robot_enabled=True, robot_tts_enabled=True, tts_output_target="auto")
    res_robot = client.post(
        "/agent/voice",
        data={"session_id": "s1", "client_mode": "desktop"},
        files={"audio_file": ("voice.webm", b"webm-bytes", "audio/webm")},
    )
    assert res_robot.status_code == 200
    assert res_robot.json()["audio_base64"] == ""
    assert laptop_synth_calls == []
    assert robot_tts_calls == ["Hello Pilot"]

    # Robot disabled -> laptop gets audio_base64 and robot receives nothing
    robot_tts_calls.clear()
    settings_store.update_general_settings(robot_enabled=False, tts_output_target="auto")
    res_laptop = client.post(
        "/agent/voice",
        data={"session_id": "s1", "client_mode": "desktop"},
        files={"audio_file": ("voice.webm", b"webm-bytes", "audio/webm")},
    )
    assert res_laptop.status_code == 200
    assert res_laptop.json()["audio_base64"] != ""
    assert len(laptop_synth_calls) == 1
    assert robot_tts_calls == []


def test_windows_notification_db_watcher_bridges_external_toasts(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)
    windows_notifications.reset_watcher_cursor(None)

    wpn_db = tmp_path / "wpndatabase.db"
    with sqlite3.connect(wpn_db) as conn:
        conn.execute("CREATE TABLE NotificationHandler (RecordId INTEGER PRIMARY KEY, PrimaryId TEXT)")
        conn.execute("CREATE TABLE Notification (Id INTEGER PRIMARY KEY, HandlerId INTEGER, Type TEXT, Payload BLOB)")
        conn.execute("INSERT INTO NotificationHandler VALUES (1, '5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App')")
        conn.execute("INSERT INTO NotificationHandler VALUES (2, 'Microsoft.Windows.Explorer')")
        conn.execute(
            "INSERT INTO Notification VALUES (10, 1, 'toast', ?)",
            (b'<toast><visual><binding><text>Old Msg</text><text>Before boot</text></binding></visual></toast>',),
        )

    # First call initializes cursor without replaying historical ID 10
    assert windows_notifications.poll_windows_notifications(db_path=wpn_db) == []

    # Simulate new WhatsApp toast + Rufus self-toast (Explorer should be ignored)
    with sqlite3.connect(wpn_db) as conn:
        conn.execute(
            "INSERT INTO Notification VALUES (11, 1, 'toast', ?)",
            (b'<toast><visual><binding><text>Tarun</text><text>Come online for demo</text></binding></visual></toast>',),
        )
        conn.execute(
            "INSERT INTO Notification VALUES (12, 2, 'toast', ?)",
            (b'<toast><visual><binding><text>Focus session ended: Deep</text></binding></visual></toast>',),
        )

    items = windows_notifications.poll_windows_notifications(db_path=wpn_db)
    assert len(items) == 1
    assert items[0]["title"] == "WhatsApp: Tarun"
    assert items[0]["body"] == "Come online for demo"


def test_weather_mcp_and_spotify_split_by_singer(monkeypatch):
    def fake_http(url: str, timeout: float = 8.0):
        if "geocoding-api.open-meteo.com" in url:
            return {"results": [{"name": "Bengaluru", "country": "India", "latitude": 12.97, "longitude": 77.59}]}
        return {
            "current": {
                "temperature_2m": 26.5,
                "apparent_temperature": 27.1,
                "relative_humidity_2m": 61,
                "wind_speed_10m": 11.2,
                "weather_code": 2,
            },
            "daily": {
                "time": ["2026-12-18"],
                "temperature_2m_max": [29.0],
                "temperature_2m_min": [18.5],
                "precipitation_probability_max": [15],
                "weather_code": [2],
            },
        }

    monkeypatch.setattr(weather_tools, "_http_get_json", fake_http)
    weather_out = weather_tools.get_weather("Bengaluru", days=1)
    assert "Bengaluru, India" in weather_out
    assert "Partly cloudy" in weather_out
    assert "26.5°C" in weather_out

    # Spotify singer split + playlist creation
    monkeypatch.setattr(spotify_tools, "get_valid_access_token", lambda: ("tok123", "free"))
    posted_adds = []

    def fake_spotify_api(method: str, path: str, token: str, json_body=None):
        if method == "GET" and path.startswith("/me/tracks"):
            return 200, {
                "items": [
                    {"track": {"uri": "spotify:track:1", "name": "Tum Hi Ho", "artists": [{"name": "Arijit Singh"}]}},
                    {"track": {"uri": "spotify:track:2", "name": "Channa Mereya", "artists": [{"name": "Arijit Singh"}]}},
                    {"track": {"uri": "spotify:track:3", "name": "Blinding Lights", "artists": [{"name": "The Weeknd"}]}},
                ]
            }
        if method == "GET" and path.startswith("/me/playlists"):
            return 200, {"items": []}
        if method == "GET" and path.startswith("/search?q=") and "type=playlist" in path:
            return 200, {"playlists": {"items": []}}
        if method == "GET" and path == "/me":
            return 200, {"id": "pilot1"}
        if method == "POST" and path == "/users/pilot1/playlists":
            return 201, {"id": "pl_arijit", "uri": "spotify:playlist:pl_arijit", "name": json_body["name"]}
        if method == "GET" and path.startswith("/playlists/pl_arijit/tracks"):
            return 200, {"items": []}
        if method == "POST" and path == "/playlists/pl_arijit/tracks":
            posted_adds.append(json_body["uris"])
            return 201, {"snapshot_id": "snap1"}
        return 404, {}

    monkeypatch.setattr(spotify_tools, "_spotify_api_request", fake_spotify_api)
    preview = spotify_tools.spotify_library("split_by_artist", "")
    assert "Arijit Singh (2)" in preview
    assert "The Weeknd (1)" in preview

    created = spotify_tools.spotify_library("split_by_artist", "Arijit Singh")
    assert "Arijit Singh Mix" in created
    assert posted_adds == [["spotify:track:1", "spotify:track:2"]]
