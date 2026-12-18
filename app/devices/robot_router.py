"""Robot companion REST bridge: live MQTT status, display moods, 8kHz DAC TTS PCM streaming, and privacy-safe alerts."""
import asyncio
from collections import OrderedDict
import io
import logging
from pathlib import Path
import socket
import struct
from typing import Literal
from uuid import uuid4
import wave

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field

from app.agent.stt_client import transcribe_audio
from app.agent.tts_client import synthesize_speech
from app.realtime import mqtt_client
from app.settings.settings_store import get_robot_settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/robot", tags=["robot"])

_MAX_CLIPS = 16
_TTS_CLIPS: OrderedDict[str, bytes] = OrderedDict()


def _detect_lan_ip(peer_ip: str | None = None) -> str:
    """Resolve the local IPv4 interface able to reach peer_ip (or the ESP32's last known IP)."""
    if peer_ip and peer_ip not in {"127.0.0.1", "0.0.0.0"}:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((peer_ip, 80))
                return str(s.getsockname()[0])
        except Exception:
            pass
    try:
        rt = mqtt_client.get_robot_runtime_status()
        robot_ip = rt.get("ip")
        if robot_ip and robot_ip not in {"127.0.0.1", "0.0.0.0"}:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((str(robot_ip), 80))
                return str(s.getsockname()[0])
    except Exception:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return str(s.getsockname()[0])
    except Exception:
        return "127.0.0.1"


def _clean_robot_wav(wav_bytes: bytes) -> tuple[bytes, int, int, int, float]:
    """Remove INMP441 DC offset, normalize quiet speech, and return (wav, ac_peak, dc_mean, rms, dur_s)."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            rate = wf.getframerate() or 16000
            frames = wf.readframes(wf.getnframes())
            if sampwidth != 2 or not frames:
                return wav_bytes, 0, 0, 0, 0.0
            n = len(frames) // 2
            samples = struct.unpack(f"<{n}h", frames)
            if channels > 1:
                samples = tuple(samples[i] for i in range(0, n, channels))
                n = len(samples)
            if n == 0:
                return wav_bytes, 0, 0, 0, 0.0

            dc_mean = sum(samples) // n
            centered = [v - dc_mean for v in samples]
            ac_peak = max((abs(v) for v in centered), default=0)
            rms = int((sum(v * v for v in centered) / n) ** 0.5)
            dur_s = n / float(rate)

            if ac_peak >= 60:
                scale = min(16.0, 22000.0 / float(ac_peak))
                norm = [max(-32768, min(32767, int(round(v * scale)))) for v in centered]
            else:
                norm = centered

            out_buf = io.BytesIO()
            with wave.open(out_buf, "wb") as out_wf:
                out_wf.setnchannels(1)
                out_wf.setsampwidth(2)
                out_wf.setframerate(rate)
                out_wf.writeframes(struct.pack(f"<{n}h", *norm))
            return out_buf.getvalue(), ac_peak, dc_mean, rms, dur_s
    except Exception:
        return wav_bytes, 0, 0, 0, 0.0


def wav_bytes_to_8khz_u8_pcm(wav_bytes: bytes) -> bytes:
    """Convert a standard WAV file (e.g. Piper 22.05kHz 16-bit mono) into 8kHz unsigned 8-bit PCM."""
    if not wav_bytes:
        return b""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        src_rate = wf.getframerate()
        frames = wf.readframes(wf.getnframes())

    if sampwidth != 2 or not frames or src_rate <= 0:
        return b""

    total_samples = len(frames) // 2
    raw_ints = struct.unpack(f"<{total_samples}h", frames)
    if channels > 1:
        mono = [sum(raw_ints[i : i + channels]) // channels for i in range(0, total_samples, channels)]
    else:
        mono = list(raw_ints)

    src_len = len(mono)
    if src_len == 0:
        return b""

    target_rate = 8000
    target_len = max(1, int(round(src_len * (target_rate / float(src_rate)))))
    out = bytearray(target_len)
    ratio = (src_len - 1) / float(max(1, target_len - 1)) if target_len > 1 else 0.0

    for i in range(target_len):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        s0 = mono[idx]
        s1 = mono[min(idx + 1, src_len - 1)]
        interp = s0 + (s1 - s0) * frac
        val_u8 = max(0, min(255, int(round(interp / 256.0)) + 128))
        out[i] = val_u8

    return bytes(out)


def _store_pcm_clip(pcm_bytes: bytes) -> str:
    clip_id = uuid4().hex[:12]
    _TTS_CLIPS[clip_id] = pcm_bytes
    while len(_TTS_CLIPS) > _MAX_CLIPS:
        _TTS_CLIPS.popitem(last=False)
    return clip_id


def privacy_redacted_alert_label(kind: str) -> str:
    """Return a non-sensitive alert label for physical OLED display (never leaks private bodies)."""
    k = (kind or "").strip().lower()
    if k == "reminder":
        return "Reminder Alert"
    if k == "timer":
        return "Focus Complete"
    return "New Notification"


def notify_robot_for_alerts(notifications: list[dict]) -> None:
    """Dispatch privacy-redacted OLED alert + chime over MQTT when robot companion is enabled."""
    if not notifications:
        return
    cfg = get_robot_settings()
    if not cfg.get("robotEnabled"):
        return
    if not mqtt_client.is_mqtt_connected():
        return
    device_id = cfg.get("robotDeviceId") or "rufus-001"
    latest = notifications[-1]
    label = privacy_redacted_alert_label(str(latest.get("kind", "")))
    try:
        mqtt_client.publish_display_command(device_id, f"ntf-{uuid4().hex[:8]}", "alert", label)
    except Exception as exc:
        logger.debug("Failed to publish robot alert: %s", exc)


async def speak_on_robot(text: str, host_base_url: str | None = None) -> str:
    """Synthesize Piper speech -> 8kHz u8 PCM and publish HTTP playback URL over MQTT."""
    clean_text = (text or "").strip()
    if not clean_text:
        raise ValueError("Speech text cannot be empty")
    wav_bytes = await synthesize_speech(clean_text)
    pcm = wav_bytes_to_8khz_u8_pcm(wav_bytes)
    if not pcm:
        raise RuntimeError("Failed to encode 8kHz PCM speech")
    clip_id = _store_pcm_clip(pcm)
    cfg = get_robot_settings()
    device_id = cfg.get("robotDeviceId") or "rufus-001"
    robot_ip = mqtt_client.get_robot_runtime_status(device_id).get("ip")
    base = (host_base_url or f"http://{_detect_lan_ip(robot_ip)}:8000").rstrip("/")
    url = f"{base}/robot/tts/{clip_id}"
    mqtt_client.publish_tts_command(device_id, f"tts-{clip_id}", url)
    return url


def resolve_tts_routing_target() -> str:
    """Resolve exclusive TTS playback destination ('robot', 'laptop', or 'none') to prevent double audio."""
    cfg = get_robot_settings()
    route = str(cfg.get("ttsOutputTarget") or "auto").strip().lower()
    if route == "laptop_only":
        return "laptop"

    robot_on = bool(cfg.get("robotEnabled"))
    robot_tts = bool(cfg.get("robotTtsEnabled"))
    mqtt_ok = mqtt_client.is_mqtt_connected()
    device_id = cfg.get("robotDeviceId") or "rufus-001"
    esp_online = bool(mqtt_client.get_robot_runtime_status(device_id).get("online"))

    if route == "robot_only":
        return "robot" if (robot_on and robot_tts and mqtt_ok) else "none"
    return "robot" if (robot_on and robot_tts and mqtt_ok and esp_online) else "laptop"


async def dispatch_robot_tts_if_enabled(reply_text: str) -> None:
    """Fire-and-forget robot speaker TTS only when the routing gate selects the ESP32 speaker."""
    try:
        if resolve_tts_routing_target() != "robot":
            return
        await speak_on_robot(reply_text)
    except Exception as exc:
        logger.debug("Robot TTS dispatch skipped: %s", exc)


class RobotDisplayRequest(BaseModel):
    mode: Literal["idle", "neutral", "happy", "listening", "thinking", "sleepy", "confused", "alert"]
    content: str = Field(default="", max_length=42)
    device_id: str | None = Field(default=None, max_length=64)


class RobotSpeakRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=400)


class RobotListenRequest(BaseModel):
    duration_ms: int = Field(default=3500, ge=1000, le=6000)
    respond: bool = True
    device_id: str | None = Field(default=None, max_length=64)


@router.get("/status")
async def get_robot_status():
    cfg = get_robot_settings()
    device_id = cfg.get("robotDeviceId") or "rufus-001"
    runtime = mqtt_client.get_robot_runtime_status(device_id)
    return {
        **cfg,
        **runtime,
        "lanHost": f"http://{_detect_lan_ip(runtime.get('ip'))}:8000",
    }


@router.post("/display")
async def trigger_robot_display(req: RobotDisplayRequest):
    cfg = get_robot_settings()
    device_id = req.device_id or cfg.get("robotDeviceId") or "rufus-001"
    if not mqtt_client.is_mqtt_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MQTT broker is not connected on localhost:1883",
        )
    cmd_id = f"disp-{uuid4().hex[:8]}"
    mqtt_client.publish_display_command(device_id, cmd_id, req.mode, req.content[:42])
    return {"dispatched": True, "command_id": cmd_id, "device_id": device_id, "mode": req.mode}


@router.post("/speak")
async def trigger_robot_speak(req: RobotSpeakRequest, request: Request):
    if not mqtt_client.is_mqtt_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MQTT broker is not connected on localhost:1883",
        )
    cfg = get_robot_settings()
    device_id = cfg.get("robotDeviceId") or "rufus-001"
    robot_ip = mqtt_client.get_robot_runtime_status(device_id).get("ip")
    lan_base = f"http://{_detect_lan_ip(robot_ip)}:{request.url.port or 8000}"
    url = await speak_on_robot(req.text, host_base_url=lan_base)
    return {"dispatched": True, "url": url}


@router.post("/listen")
async def trigger_robot_listen(req: RobotListenRequest, request: Request):
    cfg = get_robot_settings()
    device_id = req.device_id or cfg.get("robotDeviceId") or "rufus-001"
    if not mqtt_client.is_mqtt_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MQTT broker is not connected on localhost:1883",
        )
    cmd_id = f"lst-{uuid4().hex[:8]}"
    mqtt_client.publish_listen_command(
        device_id,
        cmd_id,
        duration_ms=req.duration_ms,
        respond=req.respond,
        backend_port=request.url.port or 8000,
    )
    return {
        "dispatched": True,
        "command_id": cmd_id,
        "device_id": device_id,
        "duration_ms": req.duration_ms,
    }


@router.post("/stt")
async def ingest_robot_stt_audio(
    request: Request,
    device_id: str = Query(default="rufus-001", max_length=64),
    respond: bool = Query(default=True),
    session_id: str = Query(default="robot-rufus-001", max_length=96),
):
    wav_bytes = await request.body()
    if len(wav_bytes) < 44:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Audio payload too small (expected WAV bytes)",
        )

    client_ip = request.client.host if request.client else None
    clean_wav, peak_abs, dc_mean, rms, dur_s = _clean_robot_wav(wav_bytes)
    try:
        dbg_dir = Path(__file__).resolve().parent.parent.parent / "tmp_cache"
        dbg_dir.mkdir(parents=True, exist_ok=True)
        (dbg_dir / "last_robot_stt.wav").write_bytes(clean_wav)
    except Exception:
        pass

    transcript = (await transcribe_audio(clean_wav, "audio/wav", vad_filter=False)).strip() if peak_abs >= 60 else ""
    logger.info(
        "[ROBOT STT] device=%s client=%s bytes=%d peak=%d dc=%d rms=%d dur=%.2fs transcript=%r",
        device_id,
        client_ip,
        len(wav_bytes),
        peak_abs,
        dc_mean,
        rms,
        dur_s,
        transcript,
    )

    cfg = get_robot_settings()
    replied = False
    reply_text = ""
    tts_url = ""

    if transcript and respond and cfg.get("robotEnabled"):
        from app.agent.graph import run_agent, sanitize_reply

        result = await run_agent(session_id, transcript, persona="companion", client_mode="robot")
        reply_text = sanitize_reply(result.get("reply", "")) or "I've handled that for you."
        replied = True
        if cfg.get("robotTtsEnabled") and mqtt_client.is_mqtt_connected():
            lan_base = f"http://{_detect_lan_ip(client_ip)}:{request.url.port or 8000}"
            asyncio.create_task(speak_on_robot(reply_text, host_base_url=lan_base))
        elif mqtt_client.is_mqtt_connected():
            mqtt_client.publish_display_command(device_id, f"stt-{uuid4().hex[:8]}", "happy", "")
    elif not transcript and mqtt_client.is_mqtt_connected():
        mqtt_client.publish_display_command(device_id, f"stt-{uuid4().hex[:8]}", "confused", "Didn't catch that")

    mqtt_client.record_robot_stt_result(device_id, transcript, reply_text)
    return {
        "device_id": device_id,
        "peak": peak_abs,
        "dc": dc_mean,
        "rms": rms,
        "duration_s": round(dur_s, 2),
        "transcript": transcript,
        "replied": replied,
        "reply": reply_text,
        "tts_url": tts_url,
    }


@router.post("/ping")
async def ping_robot_device():
    cfg = get_robot_settings()
    device_id = cfg.get("robotDeviceId") or "rufus-001"
    if not mqtt_client.is_mqtt_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MQTT broker is not connected on localhost:1883",
        )
    return await asyncio.to_thread(mqtt_client.measure_robot_ping, device_id, 2.5)


@router.post("/detach")
async def emergency_detach_servos():
    cfg = get_robot_settings()
    device_id = cfg.get("robotDeviceId") or "rufus-001"
    if not mqtt_client.is_mqtt_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MQTT broker is not connected on localhost:1883",
        )
    cmd_id = f"det-{uuid4().hex[:8]}"
    mqtt_client.publish_stunt_command(device_id, cmd_id, "detach")
    return {"dispatched": True, "command_id": cmd_id, "device_id": device_id, "action": "detach"}


@router.get("/tts/{clip_id}")
async def fetch_robot_tts_pcm(clip_id: str):
    pcm = _TTS_CLIPS.get(clip_id)
    if pcm is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="TTS clip expired")
    return Response(content=pcm, media_type="application/octet-stream")
