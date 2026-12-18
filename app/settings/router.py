from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.settings.settings_store import (
    add_custom_model,
    delete_custom_model,
    get_settings_snapshot,
    test_provider_connection,
    update_general_settings,
    update_provider_config,
)
from app.settings.voice_preferences import list_available_voices, set_voice_preference

router = APIRouter(tags=["settings"])


class VoicePreferenceRequest(BaseModel):
    session_id: str = Field(..., min_length=1)
    voice_path: str = Field(..., min_length=1)


class UpdateSettingsRequest(BaseModel):
    default_provider: str | None = None
    default_model: str | None = None
    auto_fallback_ollama: bool | None = None
    request_timeout_seconds: int | None = Field(default=None, ge=0, le=3600)
    active_persona: str | None = None
    persona_custom_note: str | None = Field(default=None, max_length=500)
    default_voice_path: str | None = None
    robot_enabled: bool | None = None
    robot_tts_enabled: bool | None = None
    robot_device_id: str | None = Field(default=None, max_length=64)
    tts_output_target: str | None = None
    desktop_tts_muted: bool | None = None
    island_tts_muted: bool | None = None
    island_notifications_enabled: bool | None = None
    island_music_enabled: bool | None = None
    island_auto_collapse_seconds: int | None = Field(default=None, ge=0, le=60)


class UpdateProviderRequest(BaseModel):
    base_url: str | None = None
    api_key: str | None = None
    clear_key: bool = False


class AddCustomModelRequest(BaseModel):
    provider_id: str = Field(..., min_length=1)
    model_id: str = Field(..., min_length=1, max_length=160)
    display_name: str = Field(default="", max_length=120)
    tag: str = Field(default="Custom", max_length=24)
    supports_tools: bool = True


@router.get("/voices")
async def get_voices() -> dict[str, list[dict[str, str]]]:
    return {"voices": list_available_voices()}


@router.post("/settings/voice")
async def set_voice(request: VoicePreferenceRequest) -> dict[str, str]:
    try:
        return set_voice_preference(request.session_id, request.voice_path)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/settings")
async def api_get_settings(include_live_ollama: bool = Query(default=True)):
    return get_settings_snapshot(include_live_ollama=include_live_ollama)


@router.patch("/settings")
async def api_update_settings(req: UpdateSettingsRequest):
    try:
        return update_general_settings(
            default_provider=req.default_provider,
            default_model=req.default_model,
            auto_fallback_ollama=req.auto_fallback_ollama,
            request_timeout_seconds=req.request_timeout_seconds,
            active_persona=req.active_persona,
            persona_custom_note=req.persona_custom_note,
            default_voice_path=req.default_voice_path,
            robot_enabled=req.robot_enabled,
            robot_tts_enabled=req.robot_tts_enabled,
            robot_device_id=req.robot_device_id,
            tts_output_target=req.tts_output_target,
            desktop_tts_muted=req.desktop_tts_muted,
            island_tts_muted=req.island_tts_muted,
            island_notifications_enabled=req.island_notifications_enabled,
            island_music_enabled=req.island_music_enabled,
            island_auto_collapse_seconds=req.island_auto_collapse_seconds,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.put("/settings/providers/{provider_id}")
async def api_update_provider(provider_id: str, req: UpdateProviderRequest):
    try:
        return update_provider_config(
            provider_id,
            base_url=req.base_url,
            api_key=req.api_key,
            clear_key=req.clear_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/settings/providers/{provider_id}/test")
async def api_test_provider(provider_id: str):
    try:
        return test_provider_connection(provider_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/settings/models")
async def api_add_custom_model(req: AddCustomModelRequest):
    try:
        return add_custom_model(
            provider_id=req.provider_id,
            model_id=req.model_id,
            display_name=req.display_name,
            tag=req.tag,
            supports_tools=req.supports_tools,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/settings/models/{entry_id}")
async def api_delete_custom_model(entry_id: str):
    try:
        res = delete_custom_model(entry_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Model entry not found")
    return res
