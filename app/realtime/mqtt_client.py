import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
import threading
import time
from typing import Any, Optional
from uuid import uuid4

import paho.mqtt.client as mqtt

from app.config import get_settings
from app.db.session import SessionLocal
from app.devices.models import Device
from app.realtime import topics


logger = logging.getLogger(__name__)
ONLINE_STALE_SECONDS = 75.0


@dataclass(frozen=True)
class MqttDeviceEvent:
    device_id: str
    topic: str
    event_type: str
    payload: dict[str, Any]
    received_at: datetime


event_queue: asyncio.Queue[MqttDeviceEvent] = asyncio.Queue()
_client: Optional[mqtt.Client] = None
_loop: Optional[asyncio.AbstractEventLoop] = None
_runtime_lock = threading.Lock()
_robot_runtime_state: dict[str, dict[str, Any]] = {}
_pending_pings: dict[str, dict[str, Any]] = {}


def _default_robot_entry(device_id: str, topic: str | None = None) -> dict[str, Any]:
    return {
        "deviceId": device_id,
        "online": False,
        "ip": None,
        "lastSeen": None,
        "batteryPercent": None,
        "power": "unknown",
        "rssi": None,
        "freeHeap": None,
        "uptimeSec": None,
        "oledOk": None,
        "micReady": None,
        "servosAttached": False,
        "servoAngles": [90, 90, 90, 90],
        "activeMood": "idle",
        "activeStunt": "stand",
        "pingMs": None,
        "lastPongAt": None,
        "lastAck": None,
        "lastStt": None,
        "lastTopic": topic,
    }


def _extract_device_id(topic: str) -> Optional[str]:
    parts = topic.split("/")
    if len(parts) < 4 or parts[0] != "rufus":
        return None
    return parts[1]


def _event_type_from_topic(topic: str) -> str:
    parts = topic.split("/")
    if len(parts) < 4:
        return "unknown"
    return "/".join(parts[2:])


def _queue_event(event: MqttDeviceEvent) -> None:
    if _loop and _loop.is_running():
        _loop.call_soon_threadsafe(event_queue.put_nowait, event)
    else:
        event_queue.put_nowait(event)


def _mark_device_seen(device_id: str, topic: str, payload: dict[str, Any]) -> None:
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    with _runtime_lock:
        entry = _robot_runtime_state.setdefault(device_id, _default_robot_entry(device_id, topic))
        entry["lastSeen"] = now_iso
        entry["lastTopic"] = topic
        if payload.get("ip"):
            entry["ip"] = str(payload["ip"])
        if topic.endswith("/status/online"):
            entry["online"] = bool(payload.get("online", True))
        else:
            entry["online"] = True

        if topic.endswith("/status/battery"):
            percent = payload.get("percent")
            if percent is not None:
                entry["batteryPercent"] = float(percent)
            if payload.get("power"):
                entry["power"] = str(payload["power"])
        elif topic.endswith("/status/ack"):
            entry["lastAck"] = {
                "commandId": payload.get("command_id"),
                "stunt": payload.get("stunt"),
                "status": payload.get("status"),
                "at": now_iso,
            }
        elif topic.endswith("/status/telemetry"):
            if payload.get("rssi") is not None:
                entry["rssi"] = int(payload["rssi"])
            if payload.get("free_heap") is not None:
                entry["freeHeap"] = int(payload["free_heap"])
            if payload.get("uptime_s") is not None:
                entry["uptimeSec"] = int(payload["uptime_s"])
            if "oled_ok" in payload:
                entry["oledOk"] = bool(payload["oled_ok"])
            if "mic_ready" in payload:
                entry["micReady"] = bool(payload["mic_ready"])
            if "servos_attached" in payload:
                entry["servosAttached"] = bool(payload["servos_attached"])
            if isinstance(payload.get("angles"), list) and len(payload["angles"]) == 4:
                entry["servoAngles"] = [int(a) for a in payload["angles"]]
            if payload.get("mood"):
                entry["activeMood"] = str(payload["mood"])
            if payload.get("stunt"):
                entry["activeStunt"] = str(payload["stunt"])
        elif topic.endswith("/status/pong"):
            if payload.get("rssi") is not None:
                entry["rssi"] = int(payload["rssi"])
            entry["lastPongAt"] = now_iso
            ping_id = str(payload.get("ping_id") or "")
            pending = _pending_pings.get(ping_id)
            if pending is not None:
                rtt = round((time.perf_counter() - pending["t0"]) * 1000.0, 1)
                entry["pingMs"] = rtt
                pending["rtt_ms"] = rtt
                pending["event"].set()

    # Optional Postgres sync — never crash MQTT callbacks when running local SQLite-only mode
    try:
        with SessionLocal() as db:
            device = db.get(Device, device_id)
            if device is None:
                return
            device.last_seen = now_dt
            if topic.endswith("/status/battery"):
                percent = payload.get("percent")
                if percent is not None:
                    device.battery_percent = float(percent)
            db.commit()
    except Exception as exc:
        logger.debug("Skipping optional Postgres device sync for %s: %s", device_id, exc)


def on_connect(client: mqtt.Client, userdata: Any, flags: Any, reason_code: Any, properties: Any = None) -> None:
    logger.info("MQTT backend connected: reason_code=%s", reason_code)
    client.subscribe(
        [
            (topics.SENSOR_TOPIC_FILTER, 0),
            (topics.ACK_STATUS_TOPIC_FILTER, 0),
            (topics.BATTERY_STATUS_TOPIC_FILTER, 0),
            (topics.ONLINE_STATUS_TOPIC_FILTER, 0),
            (topics.PONG_STATUS_TOPIC_FILTER, 0),
            (topics.TELEMETRY_STATUS_TOPIC_FILTER, 0),
        ]
    )


def on_message(client: mqtt.Client, userdata: Any, message: mqtt.MQTTMessage) -> None:
    try:
        payload = json.loads(message.payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        logger.warning("Ignoring malformed MQTT payload on %s: %s", message.topic, exc)
        return

    device_id = _extract_device_id(message.topic)
    if device_id is None:
        logger.warning("Ignoring MQTT message on unexpected topic: %s", message.topic)
        return

    event = MqttDeviceEvent(
        device_id=device_id,
        topic=message.topic,
        event_type=_event_type_from_topic(message.topic),
        payload=payload,
        received_at=datetime.now(timezone.utc),
    )
    logger.info("MQTT event received: device_id=%s topic=%s payload=%s", device_id, message.topic, payload)
    _mark_device_seen(device_id, message.topic, payload)
    _queue_event(event)


def connect_mqtt() -> mqtt.Client:
    global _client, _loop

    settings = get_settings()
    try:
        _loop = asyncio.get_running_loop()
    except RuntimeError:
        _loop = None

    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="rufus-backend")
    if settings.mqtt_username:
        client.username_pw_set(settings.mqtt_username, settings.mqtt_password)
    client.reconnect_delay_set(min_delay=1, max_delay=15)
    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(settings.mqtt_broker_host, settings.mqtt_broker_port)
    client.loop_start()
    _client = client
    return client


def disconnect_mqtt() -> None:
    global _client
    if _client is None:
        return
    _client.loop_stop()
    _client.disconnect()
    _client = None


def is_mqtt_connected() -> bool:
    return bool(_client is not None and _client.is_connected())


def get_robot_runtime_status(device_id: str = "rufus-001") -> dict[str, Any]:
    with _runtime_lock:
        entry = dict(_robot_runtime_state.get(device_id, _default_robot_entry(device_id)))
    if entry.get("online") and entry.get("lastSeen"):
        try:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(entry["lastSeen"])).total_seconds()
            if age > ONLINE_STALE_SECONDS:
                entry["online"] = False
        except Exception:
            pass
    entry["mqttConnected"] = is_mqtt_connected()
    return entry


def publish(topic: str, payload: dict[str, Any]) -> None:
    if _client is None:
        raise RuntimeError("MQTT client is not connected")
    _client.publish(topic, json.dumps(payload), qos=0)


def publish_stunt_command(
    device_id: str,
    command_id: str,
    stunt_name: str,
    poses: list[dict[str, int]] | None = None,
) -> None:
    with _runtime_lock:
        entry = _robot_runtime_state.setdefault(device_id, _default_robot_entry(device_id))
        if stunt_name == "detach":
            entry["servosAttached"] = False
        else:
            entry["activeStunt"] = stunt_name
            if poses:
                last = poses[-1]
                entry["servoAngles"] = [
                    int(last.get("fl", 90)),
                    int(last.get("fr", 90)),
                    int(last.get("bl", 90)),
                    int(last.get("br", 90)),
                ]
    payload: dict[str, Any] = {"command_id": command_id, "stunt_name": stunt_name}
    if poses:
        payload["poses"] = poses
    publish(topics.format_topic(topics.STUNT_COMMAND_TOPIC, device_id), payload)


def publish_display_command(device_id: str, command_id: str, mode: str, content: str = "") -> None:
    with _runtime_lock:
        entry = _robot_runtime_state.setdefault(device_id, _default_robot_entry(device_id))
        entry["activeMood"] = mode
    publish(
        topics.format_topic(topics.DISPLAY_COMMAND_TOPIC, device_id),
        {"command_id": command_id, "mode": mode, "content": content},
    )


def measure_robot_ping(device_id: str = "rufus-001", timeout_s: float = 2.5) -> dict[str, Any]:
    """Measure live MQTT round-trip latency (commands/ping -> status/pong) in milliseconds."""
    if not is_mqtt_connected():
        raise RuntimeError("MQTT broker is not connected")
    ping_id = uuid4().hex[:10]
    evt = threading.Event()
    slot: dict[str, Any] = {"event": evt, "t0": time.perf_counter(), "rtt_ms": None}
    with _runtime_lock:
        _pending_pings[ping_id] = slot
    try:
        publish(
            topics.format_topic(topics.PING_COMMAND_TOPIC, device_id),
            {"ping_id": ping_id, "ts_ms": int(time.time() * 1000)},
        )
        ok = evt.wait(timeout=timeout_s)
        return {
            "ok": ok,
            "deviceId": device_id,
            "pingMs": slot["rtt_ms"] if ok else None,
            "detail": None if ok else "Timed out waiting for ESP32 pong",
        }
    finally:
        with _runtime_lock:
            _pending_pings.pop(ping_id, None)


def publish_tts_command(device_id: str, command_id: str, url: str) -> None:
    publish(
        topics.format_topic(topics.TTS_COMMAND_TOPIC, device_id),
        {"command_id": command_id, "url": url},
    )


def publish_listen_command(
    device_id: str,
    command_id: str,
    duration_ms: int = 3500,
    respond: bool = True,
    backend_port: int = 8000,
) -> None:
    publish(
        topics.format_topic(topics.LISTEN_COMMAND_TOPIC, device_id),
        {
            "command_id": command_id,
            "duration_ms": duration_ms,
            "respond": respond,
            "backend_port": backend_port,
        },
    )


def record_robot_stt_result(device_id: str, transcript: str, reply: str = "") -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with _runtime_lock:
        entry = _robot_runtime_state.setdefault(device_id, _default_robot_entry(device_id, "http/stt"))
        entry["lastSeen"] = now_iso
        entry["online"] = True
        entry["lastStt"] = {
            "transcript": transcript,
            "reply": reply,
            "at": now_iso,
        }


def get_event_queue() -> asyncio.Queue[MqttDeviceEvent]:
    return event_queue
