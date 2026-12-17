import asyncio
import logging
import os
from pathlib import Path
import tempfile
from typing import Any, Optional

from app.config import get_settings

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent.parent
WHISPER_DIR = BASE_DIR / "models" / "whisper"

_whisper_model: Optional[Any] = None
_whisper_model_size: Optional[str] = None


class SpeechToTextError(RuntimeError):
    """Raised when local faster-whisper cannot transcribe audio."""


def _suffix_for_mime_type(mime_type: str) -> str:
    if "webm" in mime_type:
        return ".webm"
    if "mpeg" in mime_type or "mp3" in mime_type:
        return ".mp3"
    if "wav" in mime_type:
        return ".wav"
    return ".audio"


def load_whisper_model() -> Any:
    global _whisper_model, _whisper_model_size

    settings = get_settings()
    if _whisper_model is not None and _whisper_model_size == settings.whisper_model_size:
        return _whisper_model

    from faster_whisper import WhisperModel

    WHISPER_DIR.mkdir(parents=True, exist_ok=True)
    # Try local cached weights first to avoid slow/offline HuggingFace Hub checks at startup.
    try:
        _whisper_model = WhisperModel(
            settings.whisper_model_size,
            device="cpu",
            compute_type="int8",
            download_root=str(WHISPER_DIR),
            local_files_only=True,
        )
    except Exception:
        _whisper_model = WhisperModel(
            settings.whisper_model_size,
            device="cpu",
            compute_type="int8",
            download_root=str(WHISPER_DIR),
            local_files_only=False,
        )
    _whisper_model_size = settings.whisper_model_size
    return _whisper_model


def _transcribe_local_sync(audio_bytes: bytes, mime_type: str, vad_filter: bool = True) -> str:
    if not audio_bytes or len(audio_bytes) < 1000:
        logger.info("Audio payload too small (%d bytes), skipping transcription", len(audio_bytes) if audio_bytes else 0)
        return ""

    suffix = _suffix_for_mime_type(mime_type)
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as audio_file:
        audio_file.write(audio_bytes)
        audio_path = audio_file.name

    try:
        from app.mcp_servers.whatsapp.contacts import get_top_contact_names
        top_names = get_top_contact_names(limit=25)
    except Exception:
        top_names = []

    base_terms = ["Rufus", "WhatsApp", "Spotify", "Notepad", "Calculator", "playlist", "Liked Songs"]
    all_terms = base_terms + [n for n in top_names if n]
    prompt_hint = ", ".join(all_terms)
    hotwords_hint = " ".join(all_terms[:30])

    try:
        segments, _info = load_whisper_model().transcribe(
            audio_path,
            initial_prompt=prompt_hint,
            hotwords=hotwords_hint,
            vad_filter=vad_filter,
            condition_on_previous_text=False,
        )
        return " ".join(segment.text.strip() for segment in segments if segment.text.strip()).strip()
    except Exception as exc:
        raise SpeechToTextError(f"Local faster-whisper transcription failed: {exc}") from exc
    finally:
        if os.path.exists(audio_path):
            os.unlink(audio_path)


async def transcribe_audio(audio_bytes: bytes, mime_type: str, vad_filter: bool = True) -> str:
    return await asyncio.to_thread(_transcribe_local_sync, audio_bytes, mime_type, vad_filter)
