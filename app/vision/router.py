"""REST endpoints for Mood & Vision: model readiness, face enrollment, and on-demand camera scans."""
from __future__ import annotations

import asyncio
import base64
import logging
from typing import List
from uuid import uuid4

import cv2
import numpy as np
from fastapi import APIRouter, File, Form, HTTPException, UploadFile, status
from pydantic import BaseModel, Field

from app.agent.emotion import get_observed_vision_state, set_observed_vision_state
from app.agent.hybrid_memory import hybrid_memory
from app.realtime import mqtt_client
from app.settings.settings_store import get_robot_settings
from app.vision.engine import (
    capture_webcam_frames,
    enroll_person_from_images,
    get_vision_service,
    identify_and_analyze_webcam,
)
from app.vision.face_store import (
    KNOWN_FACES_DIR,
    MENU_FILE,
    delete_enrolled_folder,
    record_face_observation,
    save_enrolled_folder,
    sync_directory_to_db,
    update_folder_profile,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/vision", tags=["vision"])


class WebcamEnrollRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    relationship: str = Field(default="", max_length=80)
    notes: str = Field(default="", max_length=400)


class UpdateFaceRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    relationship: str | None = Field(default=None, max_length=80)
    notes: str | None = Field(default=None, max_length=400)


class ScanRequest(BaseModel):
    sync_robot: bool = True


def _sync_roboeyes_if_connected(mood: str, alert_banner: str = "") -> bool:
    cfg = get_robot_settings()
    if not cfg.get("robotEnabled") or not mqtt_client.is_mqtt_connected():
        return False
    device_id = cfg.get("robotDeviceId") or "rufus-001"
    mqtt_client.publish_display_command(
        device_id,
        f"vis-{uuid4().hex[:8]}",
        mood or "idle",
        alert_banner,
    )
    return True


@router.get("/status")
async def vision_status():
    models = get_vision_service().models_status()
    faces = await asyncio.to_thread(sync_directory_to_db)
    robot_cfg = get_robot_settings()
    return {
        "models": models,
        "enrolled_count": len(faces),
        "robot_enabled": bool(robot_cfg.get("robotEnabled")),
        "mqtt_connected": mqtt_client.is_mqtt_connected(),
        "last_observation": get_observed_vision_state(),
        "faces_dir": str(KNOWN_FACES_DIR),
        "menu_file": str(MENU_FILE),
    }


@router.get("/faces")
async def list_faces():
    faces = await asyncio.to_thread(sync_directory_to_db)
    return {"faces": faces, "menu_file": str(MENU_FILE)}


@router.post("/faces/enroll-webcam")
async def enroll_face_webcam(req: WebcamEnrollRequest):
    def _run():
        frames = capture_webcam_frames(num_frames=4, delay_ms=90)
        mean_emb, thumb_bytes = enroll_person_from_images(frames)
        thumb_b64 = base64.b64encode(thumb_bytes).decode("ascii") if thumb_bytes else ""
        return save_enrolled_folder(
            name=req.name,
            relationship=req.relationship,
            description=req.notes,
            images_bgr=frames[:2],
            embedding_vec=mean_emb,
            thumbnail_b64=thumb_b64,
        )

    try:
        face = await asyncio.to_thread(_run)
        return {"enrolled": True, "face": face}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/faces/enroll-upload")
async def enroll_face_upload(
    name: str = Form(..., min_length=1, max_length=64),
    relationship: str = Form(""),
    notes: str = Form(""),
    images: List[UploadFile] = File(...),
):
    raw_images: list[np.ndarray] = []
    for file in images:
        raw = await file.read()
        if not raw:
            continue
        arr = np.frombuffer(raw, dtype=np.uint8)
        decoded = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if decoded is not None and decoded.size > 0:
            raw_images.append(decoded)

    if not raw_images:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No readable image files uploaded (JPG/PNG expected).",
        )

    def _run_upload():
        mean_emb, thumb_bytes = enroll_person_from_images(raw_images)
        thumb_b64 = base64.b64encode(thumb_bytes).decode("ascii") if thumb_bytes else ""
        return save_enrolled_folder(
            name=name,
            relationship=relationship,
            description=notes,
            images_bgr=raw_images,
            embedding_vec=mean_emb,
            thumbnail_b64=thumb_b64,
        )

    try:
        face = await asyncio.to_thread(_run_upload)
        return {"enrolled": True, "face": face}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.patch("/faces/{face_id}")
async def update_face(face_id: str, req: UpdateFaceRequest):
    updated = update_folder_profile(
        face_id,
        name=req.name,
        relationship=req.relationship,
        description=req.notes,
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Enrolled face not found")
    return {"face": updated}


@router.delete("/faces/{face_id}")
async def delete_face(face_id: str):
    if not delete_enrolled_folder(face_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Enrolled face not found")
    return {"deleted": True, "id": face_id}


@router.post("/scan")
async def run_live_vision_scan(req: ScanRequest | None = None):
    """Run an on-demand webcam face recognition + emotion snapshot from the Mood & Vision tab."""
    await asyncio.to_thread(sync_directory_to_db)
    enrolled = hybrid_memory.list_known_faces(include_blobs=True)
    try:
        res = await asyncio.to_thread(identify_and_analyze_webcam, enrolled)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if res.get("face_detected"):
        if res.get("recognized") and res.get("person_id"):
            record_face_observation(res["person_id"], res["emotion"])
        set_observed_vision_state(
            emotion=res["emotion"],
            raw_emotion=res["raw_emotion"],
            emotion_confidence=res["emotion_confidence"],
            person_name=res.get("name"),
            person_id=res.get("person_id"),
            roboeyes_mood=res["roboeyes_mood"],
        )
        if req is None or req.sync_robot:
            banner = f"Hi {res['name']}!" if res.get("recognized") and res.get("name") else ""
            res["robot_synced"] = _sync_roboeyes_if_connected(res["roboeyes_mood"], banner)
    else:
        res["robot_synced"] = False

    return res
