"""REST and Server-Sent Events (SSE) API for Rufus persistent notifications and DND mode."""
import asyncio
import json
from typing import AsyncIterator

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.productivity.notifications_store import (
    clear_notifications,
    delete_notification,
    list_notifications,
    mark_all_notifications_read,
    mark_notification_read,
    notification_hub,
    set_dnd_enabled,
)

router = APIRouter(prefix="/notifications", tags=["notifications"])


class DndRequest(BaseModel):
    enabled: bool


@router.get("")
async def api_list_notifications(limit: int = Query(default=40, ge=1, le=100)):
    return list_notifications(limit=limit)


@router.post("/dnd")
async def api_set_dnd(req: DndRequest):
    payload = set_dnd_enabled(req.enabled)
    notification_hub.flush_from_db()
    return payload


@router.post("/read-all")
async def api_mark_all_read():
    return mark_all_notifications_read()


@router.post("/{notification_id}/read")
async def api_mark_notification_read(notification_id: str):
    res = mark_notification_read(notification_id)
    if res is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    return res


@router.delete("")
async def api_clear_notifications():
    return clear_notifications()


@router.delete("/{notification_id}")
async def api_delete_notification(notification_id: str):
    res = delete_notification(notification_id)
    if res is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    return res


@router.get("/stream")
async def api_notifications_stream():
    async def event_generator() -> AsyncIterator[str]:
        queue = notification_hub.subscribe()
        snapshot = list_notifications()
        init_payload = json.dumps(
            {
                "type": "connected",
                "unreadCount": snapshot["unreadCount"],
                "dndEnabled": snapshot["dndEnabled"],
            }
        )
        yield f"event: connected\ndata: {init_payload}\n\n"
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=25.0)
                    yield f"event: notification\ndata: {json.dumps(item)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            notification_hub.unsubscribe(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
