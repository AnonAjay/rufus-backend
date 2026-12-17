from uuid import uuid4

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from app.realtime import mqtt_client
from app.settings.settings_store import get_robot_settings
from app.stunts.library import STUNT_LIBRARY


router = APIRouter(prefix="/stunts", tags=["stunts"])


class RunStuntRequest(BaseModel):
    stunt_name: str = Field(..., min_length=1, max_length=64)
    device_id: str | None = Field(default=None, max_length=64)


class CustomPoseStep(BaseModel):
    fl: int = Field(default=90, ge=15, le=165)
    fr: int = Field(default=90, ge=15, le=165)
    bl: int = Field(default=90, ge=15, le=165)
    br: int = Field(default=90, ge=15, le=165)
    hold_ms: int = Field(default=350, ge=100, le=2500)


class RunCustomPoseRequest(BaseModel):
    name: str = Field(default="custom", min_length=1, max_length=64)
    poses: list[CustomPoseStep] = Field(..., min_length=1, max_length=8)
    device_id: str | None = Field(default=None, max_length=64)


@router.get("")
async def list_stunts() -> dict[str, list[str]]:
    return {"stunts": sorted(STUNT_LIBRARY)}


@router.get("/{name}")
async def get_stunt(name: str) -> dict[str, object]:
    stunt = STUNT_LIBRARY.get(name)
    if stunt is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown stunt")
    return {"name": name, "sequence": stunt}


@router.post("/run")
async def run_stunt(req: RunStuntRequest) -> dict[str, object]:
    clean = req.stunt_name.strip().lower()
    if clean not in STUNT_LIBRARY:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Unknown stunt: {clean}")
    if not mqtt_client.is_mqtt_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MQTT broker is not connected on localhost:1883",
        )
    device_id = req.device_id or get_robot_settings().get("robotDeviceId") or "rufus-001"
    cmd_id = f"stunt-{uuid4().hex[:8]}"
    mqtt_client.publish_stunt_command(device_id, cmd_id, clean)
    return {"dispatched": True, "command_id": cmd_id, "device_id": device_id, "stunt_name": clean}


@router.post("/pose")
async def run_custom_pose(req: RunCustomPoseRequest) -> dict[str, object]:
    if not mqtt_client.is_mqtt_connected():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MQTT broker is not connected on localhost:1883",
        )
    device_id = req.device_id or get_robot_settings().get("robotDeviceId") or "rufus-001"
    cmd_id = f"pose-{uuid4().hex[:8]}"
    pose_dicts = [p.model_dump() for p in req.poses]
    mqtt_client.publish_stunt_command(device_id, cmd_id, req.name.strip()[:64], poses=pose_dicts)
    return {
        "dispatched": True,
        "command_id": cmd_id,
        "device_id": device_id,
        "stunt_name": req.name.strip()[:64],
        "steps": len(pose_dicts),
    }
