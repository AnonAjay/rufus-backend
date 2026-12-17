"""Windows GSMTC + PyCaw Audio Peak bridge for Dynamic Island Music Bar & waveforms."""
from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter
from pydantic import BaseModel

from app.mcp_servers.spotify.tools import (
    VK_MEDIA_NEXT_TRACK,
    VK_MEDIA_PLAY_PAUSE,
    VK_MEDIA_PREV_TRACK,
    VK_MEDIA_STOP,
    _send_media_key,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/media", tags=["media"])

_STATUS_MAP = {
    0: "closed",
    1: "opened",
    2: "changing",
    3: "stopped",
    4: "playing",
    5: "paused",
}

_AUDIO_METER = None


def _get_windows_audio_peak() -> float:
    """Read current Windows master output peak (0.0..1.0) via PyCaw IAudioMeterInformation."""
    global _AUDIO_METER
    try:
        import comtypes
        from ctypes import POINTER, cast
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

        comtypes.CoInitialize()
        if _AUDIO_METER is None:
            devices = AudioUtilities.GetSpeakers()
            if hasattr(devices, "Activate"):
                iface = devices.Activate(IAudioMeterInformation._iid_, CLSCTX_ALL, None)
                _AUDIO_METER = cast(iface, POINTER(IAudioMeterInformation))
            elif hasattr(devices, "_dev"):
                iface = devices._dev.Activate(IAudioMeterInformation._iid_, CLSCTX_ALL, None)
                _AUDIO_METER = cast(iface, POINTER(IAudioMeterInformation))
        if _AUDIO_METER is not None:
            peak = float(_AUDIO_METER.GetPeakValue())
            return round(max(0.0, min(1.0, peak)), 3)
    except Exception:
        _AUDIO_METER = None
    return 0.0


def _classify_source(app_id: str, title: str) -> str:
    combined = f"{app_id} {title}".lower()
    if "spotify" in combined:
        return "spotify"
    if "youtube" in combined:
        return "youtube"
    if any(b in combined for b in ("chrome", "msedge", "brave", "firefox", "opera")):
        return "browser"
    if "vlc" in combined:
        return "vlc"
    return "media"


async def read_now_playing_state() -> dict[str, Any]:
    """Query Windows GSMTC for active playback metadata + real-time audio meter peak."""
    peak = _get_windows_audio_peak()
    try:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        )

        manager = await MediaManager.request_async()
        session = manager.get_current_session()
        if session is None:
            return {
                "active": False,
                "status": "none",
                "title": "",
                "artist": "",
                "album": "",
                "source": "media",
                "app_id": "",
                "audio_peak": peak,
            }

        playback_info = session.get_playback_info()
        raw_status = int(playback_info.playback_status)
        status_str = _STATUS_MAP.get(raw_status, "paused")
        app_id = str(getattr(session, "source_app_user_model_id", "") or "")

        props = await session.try_get_media_properties_async()
        title = str(getattr(props, "title", "") or "").strip() if props else ""
        artist = str(getattr(props, "artist", "") or "").strip() if props else ""
        album = str(getattr(props, "album_title", "") or "").strip() if props else ""

        if status_str in {"closed", "stopped"} and not title:
            return {
                "active": False,
                "status": status_str,
                "title": "",
                "artist": "",
                "album": "",
                "source": "media",
                "app_id": app_id,
                "audio_peak": peak,
            }

        return {
            "active": status_str in {"playing", "paused"} and bool(title),
            "status": status_str,
            "title": title,
            "artist": artist,
            "album": album,
            "source": _classify_source(app_id, title),
            "app_id": app_id,
            "audio_peak": peak,
        }
    except Exception as exc:
        logger.debug("GSMTC query failed: %s", exc)
        return {
            "active": False,
            "status": "none",
            "title": "",
            "artist": "",
            "album": "",
            "source": "media",
            "app_id": "",
            "audio_peak": peak,
        }


class MediaControlRequest(BaseModel):
    action: Literal["play_pause", "play", "pause", "next", "prev", "stop"]


@router.get("/now-playing")
async def get_now_playing():
    return await read_now_playing_state()


@router.post("/control")
async def control_media(req: MediaControlRequest):
    act = req.action
    handled = False
    try:
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as MediaManager,
        )

        manager = await MediaManager.request_async()
        session = manager.get_current_session()
        if session is not None:
            if act == "play_pause":
                handled = bool(await session.try_toggle_play_pause_async())
            elif act == "play":
                handled = bool(await session.try_play_async())
            elif act == "pause":
                handled = bool(await session.try_pause_async())
            elif act == "next":
                handled = bool(await session.try_skip_next_async())
            elif act == "prev":
                handled = bool(await session.try_skip_previous_async())
            elif act == "stop":
                handled = bool(await session.try_stop_async())
    except Exception as exc:
        logger.debug("GSMTC control failed (%s): %s", act, exc)

    if not handled:
        key_map = {
            "play_pause": VK_MEDIA_PLAY_PAUSE,
            "play": VK_MEDIA_PLAY_PAUSE,
            "pause": VK_MEDIA_PLAY_PAUSE,
            "next": VK_MEDIA_NEXT_TRACK,
            "prev": VK_MEDIA_PREV_TRACK,
            "stop": VK_MEDIA_STOP,
        }
        handled = _send_media_key(key_map[act])

    state = await read_now_playing_state()
    return {"ok": handled, "action": act, **state}
