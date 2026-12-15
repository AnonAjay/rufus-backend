"""REST CRUD API for Calendar events unified with date-pinned Tasks in data/productivity.db."""
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.productivity.planner_store import (
    create_event,
    delete_event,
    get_calendar_month_payload,
    update_event,
)

router = APIRouter(prefix="/calendar", tags=["calendar"])


class CreateEventRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    description: str = Field(default="", max_length=1000)
    event_date: str = Field(..., min_length=1)
    start_time: str = Field(default="")
    end_time: str = Field(default="")
    all_day: bool = False
    color: str = Field(default="#22d3ee", max_length=24)
    origin: Literal["local", "google", "notion"] = "local"


class UpdateEventRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = Field(default=None, max_length=1000)
    event_date: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    all_day: bool | None = None
    color: str | None = None
    origin: Literal["local", "google", "notion"] | None = None


@router.get("")
async def api_get_calendar_month(month: str | None = Query(default=None)):
    return get_calendar_month_payload(month)


@router.post("/events")
async def api_create_calendar_event(req: CreateEventRequest):
    try:
        event = create_event(
            title=req.title,
            event_date=req.event_date,
            start_time=req.start_time,
            end_time=req.end_time,
            all_day=req.all_day,
            color=req.color,
            origin=req.origin,
            description=req.description,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    month_key = event["eventDate"][:7]
    return {"event": event, **get_calendar_month_payload(month_key)}


@router.patch("/events/{event_id}")
async def api_update_calendar_event(event_id: str, req: UpdateEventRequest):
    fields = req.model_dump(exclude_unset=True)
    try:
        updated = update_event(event_id, **fields)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Calendar event not found")
    month_key = updated["eventDate"][:7]
    return {"event": updated, **get_calendar_month_payload(month_key)}


@router.delete("/events/{event_id}")
async def api_delete_calendar_event(event_id: str, month: str | None = Query(default=None)):
    if not delete_event(event_id):
        raise HTTPException(status_code=404, detail="Calendar event not found")
    return {"deleted": True, **get_calendar_month_payload(month)}
