import io
from pathlib import Path
import struct
import wave

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.devices import robot_router
from app.realtime import mqtt_client
from app.settings import settings_store
from app.stunts.router import router as stunts_router


def _isolate(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(settings_store, "DB_PATH", tmp_path / "settings.db")
    robot_router._TTS_CLIPS.clear()
    mqtt_client._robot_runtime_state.clear()


def _make_sine_wav(sample_rate: int = 22050, duration_s: float = 0.1) -> bytes:
    n = int(sample_rate * duration_s)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = b"".join(struct.pack("<h", 12000 if (i // 20) % 2 == 0 else -12000) for i in range(n))
        wf.writeframes(frames)
    return buf.getvalue()


def test_mqtt_callbacks_resilient_without_postgres_and_privacy_alerts(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)

    # Even if Postgres SessionLocal raises, runtime status updates cleanly
    def broken_session():
        raise RuntimeError("Postgres offline")

    monkeypatch.setattr(mqtt_client, "SessionLocal", broken_session)
    mqtt_client._mark_device_seen("rufus-001", "rufus/rufus-001/status/battery", {"percent": 100, "power": "usb_5v"})
    mqtt_client._mark_device_seen("rufus-001", "rufus/rufus-001/status/ack", {"command_id": "c1", "stunt": "sit", "status": "done"})

    rt = mqtt_client.get_robot_runtime_status("rufus-001")
    assert rt["online"] is True
    assert rt["batteryPercent"] == 100.0
    assert rt["lastAck"]["stunt"] == "sit"

    # Privacy-safe alert dispatch: NEVER leaks sensitive reminder title/body
    published = []
    monkeypatch.setattr(mqtt_client, "is_mqtt_connected", lambda: True)
    monkeypatch.setattr(
        mqtt_client,
        "publish_display_command",
        lambda device_id, cmd_id, mode, content="": published.append((device_id, mode, content)),
    )

    # Disabled by default -> sends nothing
    robot_router.notify_robot_for_alerts([{"kind": "reminder", "title": "Secret bank OTP"}])
    assert published == []

    # Enabled -> sends ONLY redacted label "Reminder Alert"
    settings_store.update_general_settings(robot_enabled=True)
    robot_router.notify_robot_for_alerts([{"kind": "reminder", "title": "Secret bank OTP"}])
    assert published == [("rufus-001", "alert", "Reminder Alert")]
    assert "Secret" not in published[0][2]


def test_stunts_run_and_8khz_u8_pcm_resample(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)

    app = FastAPI()
    app.include_router(stunts_router)
    app.include_router(robot_router.router)
    client = TestClient(app)

    sent_stunts = []
    sent_tts = []
    monkeypatch.setattr(mqtt_client, "is_mqtt_connected", lambda: True)
    monkeypatch.setattr(
        mqtt_client,
        "publish_stunt_command",
        lambda d, c, s: sent_stunts.append((d, s)),
    )
    monkeypatch.setattr(
        mqtt_client,
        "publish_tts_command",
        lambda d, c, u: sent_tts.append((d, u)),
    )

    r_stunt = client.post("/stunts/run", json={"stunt_name": "paw-wave"})
    assert r_stunt.status_code == 200
    assert sent_stunts == [("rufus-001", "paw-wave")]

    # Resample 22050Hz 16-bit WAV -> 8kHz unsigned 8-bit PCM & stream over GET /robot/tts/{id}
    async def fake_tts(text: str) -> bytes:
        return _make_sine_wav(sample_rate=22050, duration_s=0.1)

    monkeypatch.setattr(robot_router, "synthesize_speech", fake_tts)
    r_speak = client.post("/robot/speak", json={"text": "Hello Pilot"})
    assert r_speak.status_code == 200
    clip_url = r_speak.json()["url"]
    assert "/robot/tts/" in clip_url
    assert len(sent_tts) == 1

    clip_id = clip_url.rsplit("/", 1)[-1]
    r_pcm = client.get(f"/robot/tts/{clip_id}")
    assert r_pcm.status_code == 200
    assert len(r_pcm.content) == 800  # 0.1s * 8000 Hz
    assert all(0 <= b <= 255 for b in r_pcm.content)


def test_robot_listen_and_stt_pipeline(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)

    app = FastAPI()
    app.include_router(robot_router.router)
    client = TestClient(app)

    listen_cmds = []
    monkeypatch.setattr(mqtt_client, "is_mqtt_connected", lambda: True)
    monkeypatch.setattr(
        mqtt_client,
        "publish_listen_command",
        lambda device_id, cmd_id, duration_ms=3500, respond=True, backend_port=8000: listen_cmds.append(
            (device_id, duration_ms, respond, backend_port)
        ),
    )

    r_listen = client.post("/robot/listen", json={"duration_ms": 3500, "respond": True})
    assert r_listen.status_code == 200
    assert listen_cmds == [("rufus-001", 3500, True, 8000)]

    async def fake_transcribe(audio_bytes: bytes, mime_type: str, **kwargs) -> str:
        assert mime_type == "audio/wav"
        assert audio_bytes[:4] == b"RIFF"
        return "what time is it"

    monkeypatch.setattr(robot_router, "transcribe_audio", fake_transcribe)

    wav = _make_sine_wav(sample_rate=16000, duration_s=0.1)
    # When robotEnabled is False -> transcribes without running agent reply
    r_stt = client.post("/robot/stt?device_id=rufus-001&respond=true", content=wav)
    assert r_stt.status_code == 200
    assert r_stt.json()["transcript"] == "what time is it"
    assert r_stt.json()["replied"] is False

    rt = mqtt_client.get_robot_runtime_status("rufus-001")
    assert rt["lastStt"]["transcript"] == "what time is it"


def test_robot_telemetry_ping_and_detach(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(mqtt_client, "SessionLocal", lambda: (_ for _ in ()).throw(RuntimeError("no pg")))

    mqtt_client._mark_device_seen(
        "rufus-001",
        "rufus/rufus-001/status/telemetry",
        {
            "ip": "10.73.170.206",
            "rssi": -53,
            "free_heap": 204800,
            "uptime_s": 95,
            "oled_ok": True,
            "mic_ready": False,
            "servos_attached": True,
            "angles": [90, 45, 130, 50],
            "mood": "happy",
            "stunt": "paw-wave",
        },
    )
    rt = mqtt_client.get_robot_runtime_status("rufus-001")
    assert rt["rssi"] == -53
    assert rt["freeHeap"] == 204800
    assert rt["servoAngles"] == [90, 45, 130, 50]
    assert rt["activeMood"] == "happy"
    assert rt["oledOk"] is True
    assert rt["micReady"] is False

    app = FastAPI()
    app.include_router(robot_router.router)
    app.include_router(stunts_router)
    client = TestClient(app)

    monkeypatch.setattr(mqtt_client, "is_mqtt_connected", lambda: True)

    def fake_publish(topic: str, payload: dict):
        if topic.endswith("/commands/ping"):
            mqtt_client._mark_device_seen(
                "rufus-001",
                "rufus/rufus-001/status/pong",
                {"ping_id": payload["ping_id"], "rssi": -51},
            )

    monkeypatch.setattr(mqtt_client, "publish", fake_publish)
    r_ping = client.post("/robot/ping")
    assert r_ping.status_code == 200
    assert r_ping.json()["ok"] is True
    assert r_ping.json()["pingMs"] >= 0.0

    sent = []
    monkeypatch.setattr(
        mqtt_client,
        "publish_stunt_command",
        lambda d, c, s, poses=None: sent.append((d, s, poses)),
    )
    r_det = client.post("/robot/detach")
    assert r_det.status_code == 200
    assert sent == [("rufus-001", "detach", None)]

    r_pose = client.post(
        "/stunts/pose",
        json={"name": "Peek", "poses": [{"fl": 110, "fr": 70, "bl": 90, "br": 90, "hold_ms": 400}]},
    )
    assert r_pose.status_code == 200
    assert r_pose.json()["steps"] == 1
    assert sent[-1][1] == "Peek"
    assert sent[-1][2][0]["fl"] == 110
