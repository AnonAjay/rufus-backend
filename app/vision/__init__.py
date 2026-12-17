"""Local CPU-ONNX Vision & Emotion package for Rufus."""
from app.vision.engine import (
    VisionService,
    analyze_frame_bgr,
    capture_webcam_frames,
    enroll_person_from_images,
    get_vision_service,
    identify_and_analyze_webcam,
)

__all__ = [
    "VisionService",
    "analyze_frame_bgr",
    "capture_webcam_frames",
    "enroll_person_from_images",
    "get_vision_service",
    "identify_and_analyze_webcam",
]
