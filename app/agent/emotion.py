"""Transient, TTL-scoped vision observation & emotion state for Rufus."""
from __future__ import annotations

import threading
import time
from typing import Any

_DEFAULT_TTL_SECONDS = 300.0
_LOCK = threading.Lock()
_LAST_OBSERVATION: dict[str, Any] = {
    "emotion": "neutral",
    "raw_emotion": "Neutral",
    "emotion_confidence": 0.0,
    "person_name": None,
    "person_id": None,
    "roboeyes_mood": "idle",
    "observed_at": 0.0,
}


def set_observed_vision_state(
    *,
    emotion: str = "neutral",
    raw_emotion: str = "Neutral",
    emotion_confidence: float = 0.0,
    person_name: str | None = None,
    person_id: str | None = None,
    roboeyes_mood: str = "idle",
) -> dict[str, Any]:
    """Record the latest webcam observation (shared safely with chat/agent prompts & UI)."""
    clean_emo = (emotion or "neutral").strip().lower()
    with _LOCK:
        _LAST_OBSERVATION.update(
            {
                "emotion": clean_emo,
                "raw_emotion": raw_emotion or clean_emo.title(),
                "emotion_confidence": float(emotion_confidence or 0.0),
                "person_name": person_name,
                "person_id": person_id,
                "roboeyes_mood": roboeyes_mood or "idle",
                "observed_at": time.time(),
            }
        )
        return dict(_LAST_OBSERVATION)


def get_observed_vision_state(ttl_seconds: float = _DEFAULT_TTL_SECONDS) -> dict[str, Any]:
    """Return latest observation if still fresh inside TTL, else neutral empty state."""
    with _LOCK:
        obs = dict(_LAST_OBSERVATION)
    age = time.time() - float(obs.get("observed_at") or 0.0)
    if obs.get("observed_at", 0.0) <= 0.0 or age > ttl_seconds:
        return {
            "emotion": "neutral",
            "raw_emotion": "Neutral",
            "emotion_confidence": 0.0,
            "person_name": None,
            "person_id": None,
            "roboeyes_mood": "idle",
            "observed_at": 0.0,
            "is_fresh": False,
            "age_seconds": None,
        }
    return {
        **obs,
        "is_fresh": True,
        "age_seconds": round(age, 1),
    }


def get_current_emotion(session_id: str) -> str:
    """Return the active observed user emotion if within TTL, else 'neutral'."""
    _ = session_id
    state = get_observed_vision_state()
    if state.get("is_fresh"):
        return str(state.get("emotion") or "neutral")
    return "neutral"
