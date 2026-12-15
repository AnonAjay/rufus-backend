"""REST CRUD API for unified local-first Tasks & Reminders (sync-ready for Google/Notion adapters)."""
from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from app.productivity.planner_store import (
    create_task,
    delete_task,
    drain_pending_alerts,
    list_tasks,
    toggle_task,
    update_task,
)

router = APIRouter(prefix="/tasks", tags=["tasks"])


class CreateTaskRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=300)
    notes: str = Field(default="", max_length=1000)
    due_date: str = Field(default="")
    due_time: str = Field(default="")
    priority: Literal["normal", "high", "urgent"] = "normal"
    category: Literal["engineering", "robotics", "daily", "personal"] = "engineering"
    origin: Literal["local", "google", "notion"] = "local"


class UpdateTaskRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    notes: str | None = Field(default=None, max_length=1000)
    due_date: str | None = None
    due_time: str | None = None
    priority: Literal["normal", "high", "urgent"] | None = None
    category: Literal["engineering", "robotics", "daily", "personal"] | None = None
    done: bool | None = None
    origin: Literal["local", "google", "notion"] | None = None


@router.get("")
async def api_list_tasks(
    filter_mode: str = Query(default="all", alias="filter"),
    date: str | None = None,
):
    return list_tasks(filter_mode=filter_mode, date_str=date)


@router.post("")
async def api_create_task(req: CreateTaskRequest):
    try:
        task = create_task(
            title=req.title,
            due_date=req.due_date,
            due_time=req.due_time,
            priority=req.priority,
            category=req.category,
            origin=req.origin,
            notes=req.notes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"task": task, **list_tasks()}


@router.patch("/{task_id}")
async def api_update_task(task_id: str, req: UpdateTaskRequest):
    fields = req.model_dump(exclude_unset=True)
    try:
        updated = update_task(task_id, **fields)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"task": updated, **list_tasks()}


@router.post("/{task_id}/toggle")
async def api_toggle_task(task_id: str):
    updated = toggle_task(task_id)
    if not updated:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"task": updated, **list_tasks()}


@router.delete("/{task_id}")
async def api_delete_task(task_id: str):
    if not delete_task(task_id):
        raise HTTPException(status_code=404, detail="Task not found")
    return {"deleted": True, **list_tasks()}


@router.get("/alerts")
async def api_get_due_reminder_alerts():
    alerts = drain_pending_alerts()
    return {"alerts": alerts}
