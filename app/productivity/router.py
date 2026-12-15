"""REST API endpoints for single-timer state, presets CRUD, and focus analytics."""
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.productivity.store import (
    add_timer_seconds,
    create_preset,
    delete_preset,
    get_full_productivity_snapshot,
    pause_timer,
    reset_timer,
    resume_timer,
    set_timer_duration,
    set_timer_label,
    set_timer_profile,
    start_timer,
)

router = APIRouter(prefix="/timers", tags=["timers"])


class StartTimerRequest(BaseModel):
    duration_seconds: int | None = Field(default=None, ge=1, le=86400)
    label: str | None = Field(default=None, max_length=120)
    profile: Literal["deep", "casual"] | None = None


class AdjustTimerRequest(BaseModel):
    seconds: int = Field(..., ge=-86400, le=86400)
    label: str | None = Field(default=None, max_length=120)


class ProfileRequest(BaseModel):
    profile: Literal["deep", "casual"]


class LabelRequest(BaseModel):
    label: str = Field(default="Focus Session", max_length=120)


class CreatePresetRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    seconds: int = Field(..., ge=1, le=86400)
    type: Literal["focus", "break"] = "focus"


@router.get("/state")
async def get_timers_state():
    return get_full_productivity_snapshot()


@router.post("/start")
async def api_start_timer(req: StartTimerRequest | None = None):
    if req is None:
        start_timer()
    else:
        start_timer(duration_seconds=req.duration_seconds, label=req.label, profile=req.profile)
    return get_full_productivity_snapshot()


@router.post("/pause")
async def api_pause_timer():
    pause_timer()
    return get_full_productivity_snapshot()


@router.post("/resume")
async def api_resume_timer():
    resume_timer()
    return get_full_productivity_snapshot()


@router.post("/reset")
async def api_reset_timer():
    reset_timer()
    return get_full_productivity_snapshot()


@router.post("/add")
async def api_add_timer_time(req: AdjustTimerRequest):
    add_timer_seconds(req.seconds)
    return get_full_productivity_snapshot()


@router.post("/duration")
async def api_set_timer_duration(req: AdjustTimerRequest):
    set_timer_duration(req.seconds, label=req.label)
    return get_full_productivity_snapshot()


@router.post("/profile")
async def api_set_timer_profile(req: ProfileRequest):
    set_timer_profile(req.profile)
    return get_full_productivity_snapshot()


@router.post("/label")
async def api_set_timer_label(req: LabelRequest):
    set_timer_label(req.label)
    return get_full_productivity_snapshot()


@router.post("/presets")
async def api_create_preset(req: CreatePresetRequest):
    preset = create_preset(req.name, req.seconds, req.type)
    return {"preset": preset, **get_full_productivity_snapshot()}


@router.delete("/presets/{preset_id}")
async def api_delete_preset(preset_id: str):
    deleted = delete_preset(preset_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Preset not found")
    return {"deleted": True, **get_full_productivity_snapshot()}
