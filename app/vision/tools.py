"""LangGraph agent tools for on-demand camera recognition/emotion and person memory recall."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import logging
from typing import Iterator
from uuid import uuid4

from app.agent.emotion import get_observed_vision_state, set_observed_vision_state
from app.agent.hybrid_memory import hybrid_memory
from app.realtime import mqtt_client
from app.settings.settings_store import get_robot_settings
from app.vision.engine import identify_and_analyze_webcam
from app.vision.face_store import record_face_observation, sync_directory_to_db

logger = logging.getLogger(__name__)

_CLIENT_MODE_VAR: ContextVar[str] = ContextVar("rufus_client_mode", default="desktop")


@contextmanager
def use_client_mode(mode: str | None) -> Iterator[None]:
    normalized = (mode or "desktop").strip().lower() or "desktop"
    token = _CLIENT_MODE_VAR.set(normalized)
    try:
        yield
    finally:
        _CLIENT_MODE_VAR.reset(token)


def get_client_mode() -> str:
    return _CLIENT_MODE_VAR.get()


def is_camera_vision_allowed() -> tuple[bool, str]:
    """Enforce user rule: camera recognition runs ONLY in Island Mode or when Robot Mode is enabled."""
    mode = get_client_mode()
    robot_cfg = get_robot_settings()
    robot_on = bool(robot_cfg.get("robotEnabled"))
    if mode in {"island", "robot"} or robot_on:
        return True, mode if mode in {"island", "robot"} else "robot"
    return (
        False,
        "Camera recognition is only active in Island Mode or when Robot Companion Mode is enabled. "
        "Open the floating Island bar or toggle Robot Companion on to check the camera.",
    )


def identify_person_on_camera(purpose: str = "who_is_here") -> str:
    """
    Capture an on-demand webcam snapshot, identify enrolled friends via ArcFace embeddings,
    detect facial mood, and sync Rufus's OLED eyes when Robot Companion is active.
    """
    _ = purpose
    allowed, reason_or_mode = is_camera_vision_allowed()
    if not allowed:
        return f"Blocked: {reason_or_mode}"

    sync_directory_to_db()
    enrolled = hybrid_memory.list_known_faces(include_blobs=True)
    try:
        res = identify_and_analyze_webcam(enrolled)
    except FileNotFoundError as exc:
        return f"Vision models unavailable: {exc}"
    except Exception as exc:
        return f"Camera could not be accessed: {exc}"

    if not res.get("face_detected"):
        set_observed_vision_state(emotion="neutral", raw_emotion="Neutral", emotion_confidence=0.0, person_name=None, person_id=None, roboeyes_mood="idle")
        return "I looked through the camera, but no face is clearly visible right now."

    emotion = str(res.get("emotion") or "neutral")
    emo_conf = float(res.get("emotion_confidence") or 0.0)
    roboeyes = str(res.get("roboeyes_mood") or "idle")
    recognized = bool(res.get("recognized"))
    name = res.get("name")
    person_id = res.get("person_id")

    if recognized and person_id:
        record_face_observation(person_id, emotion)

    set_observed_vision_state(
        emotion=emotion,
        raw_emotion=str(res.get("raw_emotion") or "Neutral"),
        emotion_confidence=emo_conf,
        person_name=name,
        person_id=person_id,
        roboeyes_mood=roboeyes,
    )

    robot_cfg = get_robot_settings()
    if robot_cfg.get("robotEnabled") and mqtt_client.is_mqtt_connected():
        device_id = robot_cfg.get("robotDeviceId") or "rufus-001"
        banner = f"Hi {name}!" if recognized and name else ""
        mqtt_client.publish_display_command(device_id, f"cam-{uuid4().hex[:8]}", roboeyes, banner)

    if recognized and name:
        sim = float(res.get("similarity") or 0.0)
        rel = res.get("relationship") or ""
        notes = res.get("notes") or ""
        details = [f"Recognized on camera: {name} (similarity {sim:.2f}). Mood: {emotion} ({emo_conf:.2f})."]
        if rel:
            details.append(f"Relationship: {rel}.")
        if notes:
            details.append(f"Known notes: {notes}.")
        details.append(f"Greet {name} warmly in 1-2 short natural sentences.")
        return " ".join(details)

    if not enrolled:
        return (
            f"I see an unrecognized person on camera (mood: {emotion}), and nobody has been enrolled in "
            "Mood & Vision yet. Tell the user they can enroll friends in the Mood & Vision tab."
        )

    return (
        f"I see an unrecognized person on camera (mood: {emotion}, similarity {float(res.get('similarity') or 0.0):.2f} below match threshold). "
        "Note that they are not enrolled yet."
    )


def lookup_person_memory(person_name: str = "") -> str:
    """
    Recall stored profile details, relationship notes, last-seen observation, and past chat mentions
    about an enrolled person or someone mentioned in memory.
    """
    target = (person_name or "").strip()
    if not target or target.lower() in {"him", "her", "them", "this person", "that person", "this guy"}:
        obs = get_observed_vision_state()
        if obs.get("is_fresh") and obs.get("person_name"):
            target = str(obs["person_name"])
    if not target:
        return "Which person would you like me to recall? No name or recently seen face is available."

    dossier = hybrid_memory.get_person_summary(target)
    profile = dossier.get("profile")
    memories = dossier.get("memories") or []
    mentions = dossier.get("chat_mentions") or []

    if not profile and not memories and not mentions:
        return f"I don't have any saved memories or enrolled profile for '{target}' yet."

    lines = [f"Memory summary for {dossier.get('name') or target}:"]
    if profile:
        if profile.get("relationship"):
            lines.append(f"- Relationship: {profile['relationship']}")
        if profile.get("notes"):
            lines.append(f"- Profile notes: {profile['notes']}")
        if profile.get("last_seen_at"):
            lines.append(f"- Last seen on camera: {profile['last_seen_at']} (mood: {profile.get('last_emotion', 'neutral')})")
    for m in memories[:4]:
        lines.append(f"- [{m.get('category', 'memory')}] {m.get('title', '')}: {m.get('content', '')}")
    for c in mentions[:3]:
        snippet = str(c.get("text") or "").replace("\n", " ").strip()[:140]
        if snippet:
            lines.append(f"- Past chat ({c.get('sender', 'user')}): {snippet}")
    return "\n".join(lines)


VISION_TOOL_DEFINITIONS = [
    {
        "name": "identify_person_on_camera",
        "description": (
            "Uses the laptop camera (only when Island Mode or Robot Mode is enabled) to see who is in front of "
            "the camera, match their face against enrolled friends, and read their current facial mood."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "purpose": {
                    "type": "string",
                    "description": "Brief reason, e.g. 'who_is_here' or 'check_mood'",
                }
            },
            "required": [],
        },
    },
    {
        "name": "lookup_person_memory",
        "description": (
            "Looks up saved profile facts, relationship notes, last-seen mood, and past conversation mentions "
            "about a friend, teacher, or recently seen person (e.g. 'tell me about Tarun' or 'tell me about him')."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "person_name": {
                    "type": "string",
                    "description": "Name of the person to look up, or empty if referring to the person just seen on camera ('him'/'her').",
                }
            },
            "required": ["person_name"],
        },
    },
]

VISION_TOOL_REGISTRY = {
    "identify_person_on_camera": identify_person_on_camera,
    "lookup_person_memory": lookup_person_memory,
}
