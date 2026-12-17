"""
CPU-first ONNX Vision & Emotion Inference Engine (`buffalo_l` + `HSEmotion`).

Zero GPU VRAM footprint so local Ollama (4 GB RTX 3050) and faster-whisper run
without OOM or offloading stalls. Runs strictly on-demand and releases the webcam
immediately after sampling frames.
"""
from __future__ import annotations

from collections import Counter
import logging
import math
from pathlib import Path
import threading
import time
from typing import Any

import cv2
import numpy as np

from app.config import BASE_DIR

logger = logging.getLogger(__name__)

VISION_MODELS_DIR = BASE_DIR / "models" / "vision"
DET_MODEL_PATH = VISION_MODELS_DIR / "buffalo_l" / "det_10g.onnx"
REC_MODEL_PATH = VISION_MODELS_DIR / "buffalo_l" / "w600k_r50.onnx"
EMO_MODEL_PATH = VISION_MODELS_DIR / "emotion" / "enet_b0_8_best_vgaf.onnx"

# Standard 5-point ArcFace 112x112 reference alignment coordinates
ARCFACE_DST = np.array(
    [
        [38.2946, 51.6963],
        [73.5318, 51.5014],
        [56.0252, 71.7366],
        [41.5493, 92.3655],
        [70.7299, 92.2041],
    ],
    dtype=np.float32,
)

HSEMOTION_LABELS = (
    "angry",      # 0: Anger
    "neutral",    # 1: Contempt -> mapped conservatively unless strong
    "disgust",    # 2: Disgust
    "fear",       # 3: Fear
    "happy",      # 4: Happiness
    "neutral",    # 5: Neutral
    "sad",        # 6: Sadness
    "surprised",  # 7: Surprise
)

RAW_EMOTION_NAMES = (
    "Anger",
    "Contempt",
    "Disgust",
    "Fear",
    "Happiness",
    "Neutral",
    "Sadness",
    "Surprise",
)

EMOTION_TO_ROBOEYES = {
    "happy": "happy",
    "surprised": "alert",
    "sad": "sleepy",
    "angry": "alert",
    "fear": "confused",
    "disgust": "confused",
    "neutral": "idle",
}

DEFAULT_MATCH_THRESHOLD = 0.38
DEFAULT_EMOTION_CONF_FLOOR = 0.48


def _softmax(logits: np.ndarray) -> np.ndarray:
    arr = np.asarray(logits, dtype=np.float32).reshape(-1)
    shifted = arr - np.max(arr)
    exp = np.exp(shifted)
    denom = np.sum(exp)
    return exp / (denom if denom > 0 else 1.0)


def _distance2bbox(points: np.ndarray, distance: np.ndarray) -> np.ndarray:
    x1 = points[:, 0] - distance[:, 0]
    y1 = points[:, 1] - distance[:, 1]
    x2 = points[:, 0] + distance[:, 2]
    y2 = points[:, 1] + distance[:, 3]
    return np.stack([x1, y1, x2, y2], axis=-1)


def _distance2kps(points: np.ndarray, distance: np.ndarray) -> np.ndarray:
    preds = []
    for i in range(0, distance.shape[1], 2):
        preds.append(points[:, 0] + distance[:, i])
        preds.append(points[:, 1] + distance[:, i + 1])
    return np.stack(preds, axis=-1)


def _nms(boxes: np.ndarray, scores: np.ndarray, thresh: float) -> list[int]:
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = (x2 - x1 + 1.0) * (y2 - y1 + 1.0)
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        w = np.maximum(0.0, xx2 - xx1 + 1.0)
        h = np.maximum(0.0, yy2 - yy1 + 1.0)
        inter = w * h
        ovr = inter / (areas[i] + areas[order[1:]] - inter + 1e-6)
        inds = np.where(ovr <= thresh)[0]
        order = order[inds + 1]
    return keep


class VisionService:
    """Lazy-loaded CPU ONNX Runtime session holder for SCRFD, ArcFace, and HSEmotion."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._det_sess = None
        self._rec_sess = None
        self._emo_sess = None
        self._anchor_cache: dict[tuple[int, int, int], np.ndarray] = {}

    @staticmethod
    def models_status() -> dict[str, Any]:
        det_ok = DET_MODEL_PATH.exists()
        rec_ok = REC_MODEL_PATH.exists()
        emo_ok = EMO_MODEL_PATH.exists()
        return {
            "ready": det_ok and rec_ok and emo_ok,
            "det_model": str(DET_MODEL_PATH),
            "rec_model": str(REC_MODEL_PATH),
            "emo_model": str(EMO_MODEL_PATH),
            "det_present": det_ok,
            "rec_present": rec_ok,
            "emo_present": emo_ok,
        }

    def _ensure_sessions(self) -> None:
        if self._det_sess is not None and self._rec_sess is not None and self._emo_sess is not None:
            return
        with self._lock:
            if self._det_sess is not None and self._rec_sess is not None and self._emo_sess is not None:
                return
            missing = [
                str(p)
                for p in (DET_MODEL_PATH, REC_MODEL_PATH, EMO_MODEL_PATH)
                if not p.exists()
            ]
            if missing:
                raise FileNotFoundError(
                    "Vision ONNX models are not cached locally. Run "
                    "`python rufus-backend/scripts/download_vision_models.py`. Missing: "
                    + ", ".join(missing)
                )

            import onnxruntime as ort

            opts = ort.SessionOptions()
            opts.inter_op_num_threads = 1
            opts.intra_op_num_threads = 4
            providers = ["CPUExecutionProvider"]
            self._det_sess = ort.InferenceSession(str(DET_MODEL_PATH), sess_options=opts, providers=providers)
            self._rec_sess = ort.InferenceSession(str(REC_MODEL_PATH), sess_options=opts, providers=providers)
            self._emo_sess = ort.InferenceSession(str(EMO_MODEL_PATH), sess_options=opts, providers=providers)
            logger.info("Rufus Vision ONNX sessions loaded on CPUExecutionProvider")

    def detect_faces(
        self,
        frame_bgr: np.ndarray,
        det_thresh: float = 0.5,
        nms_thresh: float = 0.4,
    ) -> list[dict[str, Any]]:
        """Detect faces and 5-point landmarks via SCRFD `det_10g.onnx`."""
        self._ensure_sessions()
        assert self._det_sess is not None

        h, w = frame_bgr.shape[:2]
        if h == 0 or w == 0:
            return []

        input_size = 640
        im_ratio = h / float(w)
        if im_ratio > 1.0:
            new_h = input_size
            new_w = max(1, int(round(input_size / im_ratio)))
        else:
            new_w = input_size
            new_h = max(1, int(round(input_size * im_ratio)))
        det_scale = new_h / float(h)

        resized = cv2.resize(frame_bgr, (new_w, new_h))
        canvas = np.zeros((input_size, input_size, 3), dtype=np.uint8)
        canvas[:new_h, :new_w, :] = resized

        blob = cv2.dnn.blobFromImage(
            canvas,
            scalefactor=1.0 / 128.0,
            size=(input_size, input_size),
            mean=(127.5, 127.5, 127.5),
            swapRB=True,
        )

        input_name = self._det_sess.get_inputs()[0].name
        output_names = [o.name for o in self._det_sess.get_outputs()]
        net_outs = self._det_sess.run(output_names, {input_name: blob})

        strides = (8, 16, 32)
        fmc = 3
        num_anchors = 2

        scores_list: list[np.ndarray] = []
        bboxes_list: list[np.ndarray] = []
        kps_list: list[np.ndarray] = []

        for idx, stride in enumerate(strides):
            scores = np.asarray(net_outs[idx]).reshape(-1)
            bbox_preds = np.asarray(net_outs[idx + fmc]).reshape(-1, 4) * stride
            kps_preds = np.asarray(net_outs[idx + fmc * 2]).reshape(-1, 10) * stride

            feat_h = input_size // stride
            feat_w = input_size // stride
            key = (feat_h, feat_w, stride)
            anchor_centers = self._anchor_cache.get(key)
            if anchor_centers is None:
                centers = np.stack(np.mgrid[:feat_h, :feat_w][::-1], axis=-1).astype(np.float32)
                centers = (centers * stride).reshape((-1, 2))
                anchor_centers = np.stack([centers] * num_anchors, axis=1).reshape((-1, 2))
                self._anchor_cache[key] = anchor_centers

            pos_inds = np.where(scores >= det_thresh)[0]
            if pos_inds.size == 0:
                continue

            pos_scores = scores[pos_inds]
            pos_anchors = anchor_centers[pos_inds]
            boxes = _distance2bbox(pos_anchors, bbox_preds[pos_inds])
            kps = _distance2kps(pos_anchors, kps_preds[pos_inds]).reshape(-1, 5, 2)

            scores_list.append(pos_scores)
            bboxes_list.append(boxes)
            kps_list.append(kps)

        if not scores_list:
            return []

        all_scores = np.concatenate(scores_list, axis=0)
        all_boxes = np.concatenate(bboxes_list, axis=0) / det_scale
        all_kps = np.concatenate(kps_list, axis=0) / det_scale

        all_boxes[:, [0, 2]] = np.clip(all_boxes[:, [0, 2]], 0, w - 1)
        all_boxes[:, [1, 3]] = np.clip(all_boxes[:, [1, 3]], 0, h - 1)

        keep = _nms(all_boxes, all_scores, nms_thresh)
        faces: list[dict[str, Any]] = []
        for idx in keep:
            box = all_boxes[idx]
            area = max(0.0, float((box[2] - box[0]) * (box[3] - box[1])))
            faces.append(
                {
                    "bbox": [float(box[0]), float(box[1]), float(box[2]), float(box[3])],
                    "score": float(all_scores[idx]),
                    "area": area,
                    "kps": all_kps[idx],
                }
            )
        faces.sort(key=lambda f: f["area"], reverse=True)
        return faces

    def compute_embedding(self, frame_bgr: np.ndarray, kps: np.ndarray) -> np.ndarray:
        """Align a detected 5-point face to 112x112 and extract a normalized 512-D ArcFace vector."""
        self._ensure_sessions()
        assert self._rec_sess is not None

        pts = np.asarray(kps, dtype=np.float32).reshape(5, 2)
        matrix, _ = cv2.estimateAffinePartial2D(pts, ARCFACE_DST, method=cv2.LMEDS)
        if matrix is None:
            raise ValueError("Failed to estimate affine transform for face alignment")
        aligned = cv2.warpAffine(frame_bgr, matrix, (112, 112), borderValue=0.0)

        blob = cv2.dnn.blobFromImage(
            aligned,
            scalefactor=1.0 / 127.5,
            size=(112, 112),
            mean=(127.5, 127.5, 127.5),
            swapRB=True,
        )
        input_name = self._rec_sess.get_inputs()[0].name
        out = self._rec_sess.run(None, {input_name: blob})[0]
        vec = np.asarray(out, dtype=np.float32).reshape(-1)
        norm = float(np.linalg.norm(vec))
        if norm > 1e-8:
            vec = vec / norm
        return vec

    def classify_emotion(
        self,
        frame_bgr: np.ndarray,
        bbox: list[float],
        confidence_floor: float = DEFAULT_EMOTION_CONF_FLOOR,
    ) -> dict[str, Any]:
        """Classify cropped face expression via `enet_b0_8_best_vgaf.onnx` with confidence gating."""
        self._ensure_sessions()
        assert self._emo_sess is not None

        h, w = frame_bgr.shape[:2]
        x1, y1, x2, y2 = bbox
        bw = max(1.0, x2 - x1)
        bh = max(1.0, y2 - y1)
        pad_x = bw * 0.12
        pad_y = bh * 0.12

        cx1 = max(0, int(math.floor(x1 - pad_x)))
        cy1 = max(0, int(math.floor(y1 - pad_y)))
        cx2 = min(w, int(math.ceil(x2 + pad_x)))
        cy2 = min(h, int(math.ceil(y2 + pad_y)))

        crop = frame_bgr[cy1:cy2, cx1:cx2]
        if crop.size == 0:
            return {"emotion": "neutral", "raw_label": "Neutral", "confidence": 1.0, "roboeyes_mood": "idle"}

        rgb = cv2.cvtColor(crop, cv2.COLOR_BGR2RGB)
        resized = cv2.resize(rgb, (224, 224))
        img = resized.astype(np.float32) / 255.0
        mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
        std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
        norm_img = (img - mean) / std
        blob = np.transpose(norm_img, (2, 0, 1))[np.newaxis, ...]

        input_name = self._emo_sess.get_inputs()[0].name
        logits = self._emo_sess.run(None, {input_name: blob})[0]
        probs = _softmax(logits)
        top_idx = int(np.argmax(probs))
        conf = float(probs[top_idx])
        raw_label = RAW_EMOTION_NAMES[top_idx] if top_idx < len(RAW_EMOTION_NAMES) else "Neutral"
        mapped = HSEMOTION_LABELS[top_idx] if top_idx < len(HSEMOTION_LABELS) else "neutral"

        if conf < confidence_floor:
            mapped = "neutral"

        return {
            "emotion": mapped,
            "raw_label": raw_label,
            "confidence": round(conf, 3),
            "roboeyes_mood": EMOTION_TO_ROBOEYES.get(mapped, "idle"),
        }


_VISION_SERVICE = VisionService()


def get_vision_service() -> VisionService:
    return _VISION_SERVICE


def capture_webcam_frames(num_frames: int = 4, delay_ms: int = 90, camera_index: int = 0) -> list[np.ndarray]:
    """Open laptop webcam safely, warm auto-exposure briefly, grab N frames, and release immediately."""
    cap = cv2.VideoCapture(camera_index, cv2.CAP_DSHOW)
    if not cap.isOpened():
        cap.release()
        cap = cv2.VideoCapture(camera_index)
    if not cap.isOpened():
        raise RuntimeError("Laptop webcam could not be opened or is busy in another app.")

    frames: list[np.ndarray] = []
    try:
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
        # Discard 2 initial warm-up frames so auto-exposure settles
        for _ in range(2):
            cap.read()
            time.sleep(0.05)

        for idx in range(max(1, num_frames)):
            ok, frame = cap.read()
            if ok and frame is not None and frame.size > 0:
                frames.append(frame)
            if idx + 1 < num_frames:
                time.sleep(max(0.02, delay_ms / 1000.0))
    finally:
        cap.release()

    if not frames:
        raise RuntimeError("Webcam opened cleanly, but returned zero valid frames.")
    return frames


def analyze_frame_bgr(frame_bgr: np.ndarray) -> dict[str, Any] | None:
    """Analyze the primary face in a single BGR image, returning bbox, embedding, and emotion."""
    svc = get_vision_service()
    faces = svc.detect_faces(frame_bgr)
    if not faces:
        return None
    primary = faces[0]
    embedding = svc.compute_embedding(frame_bgr, primary["kps"])
    emo = svc.classify_emotion(frame_bgr, primary["bbox"])
    return {
        "face_count": len(faces),
        "bbox": primary["bbox"],
        "det_score": round(primary["score"], 3),
        "embedding": embedding,
        **emo,
    }


def _match_embedding(embedding: np.ndarray, enrolled: list[dict[str, Any]], threshold: float) -> dict[str, Any] | None:
    if not enrolled:
        return None
    best: dict[str, Any] | None = None
    best_sim = -1.0
    for person in enrolled:
        ref = np.frombuffer(person["embedding_blob"], dtype=np.float32)
        if ref.shape != embedding.shape or ref.size == 0:
            continue
        sim = float(np.dot(embedding, ref))
        if sim > best_sim:
            best_sim = sim
            best = person
    if best is not None and best_sim >= threshold:
        return {**best, "similarity": round(best_sim, 3)}
    return {"id": "", "name": "", "notes": "", "relationship": "", "similarity": round(best_sim, 3)} if best else None


def enroll_person_from_images(images_bgr: list[np.ndarray]) -> tuple[np.ndarray, bytes]:
    """Extract normalized averaged 512-D embedding and small JPEG thumbnail from reference image(s)."""
    svc = get_vision_service()
    embeddings: list[np.ndarray] = []
    best_crop_bytes: bytes | None = None
    best_area = -1.0

    for frame in images_bgr:
        faces = svc.detect_faces(frame)
        if not faces:
            continue
        primary = faces[0]
        emb = svc.compute_embedding(frame, primary["kps"])
        embeddings.append(emb)
        if primary["area"] > best_area:
            best_area = primary["area"]
            x1, y1, x2, y2 = primary["bbox"]
            h, w = frame.shape[:2]
            bw, bh = max(1.0, x2 - x1), max(1.0, y2 - y1)
            cx1 = max(0, int(x1 - bw * 0.25))
            cy1 = max(0, int(y1 - bh * 0.25))
            cx2 = min(w, int(x2 + bw * 0.25))
            cy2 = min(h, int(y2 + bh * 0.25))
            thumb = cv2.resize(frame[cy1:cy2, cx1:cx2], (160, 160))
            ok, encoded = cv2.imencode(".jpg", thumb, [cv2.IMWRITE_JPEG_QUALITY, 82])
            if ok:
                best_crop_bytes = encoded.tobytes()

    if not embeddings:
        raise ValueError("No clear face detected in the provided reference image(s). Look directly at the camera with good lighting.")

    mean_emb = np.mean(np.stack(embeddings, axis=0), axis=0).astype(np.float32)
    norm = float(np.linalg.norm(mean_emb))
    if norm > 1e-8:
        mean_emb = mean_emb / norm
    return mean_emb, (best_crop_bytes or b"")


def identify_and_analyze_webcam(
    enrolled_faces: list[dict[str, Any]],
    *,
    num_frames: int = 4,
    match_threshold: float = DEFAULT_MATCH_THRESHOLD,
) -> dict[str, Any]:
    """
    Capture multiple frames from laptop webcam, aggregate 512-D embeddings + emotion votes,
    and identify the user against `known_faces`.
    """
    t0 = time.perf_counter()
    frames = capture_webcam_frames(num_frames=num_frames)
    svc = get_vision_service()

    embeddings: list[np.ndarray] = []
    emotion_votes: list[dict[str, Any]] = []
    max_faces = 0

    for frame in frames:
        faces = svc.detect_faces(frame)
        if not faces:
            continue
        max_faces = max(max_faces, len(faces))
        primary = faces[0]
        embeddings.append(svc.compute_embedding(frame, primary["kps"]))
        emotion_votes.append(svc.classify_emotion(frame, primary["bbox"]))

    elapsed_ms = round((time.perf_counter() - t0) * 1000)

    if not embeddings:
        return {
            "face_detected": False,
            "face_count": 0,
            "recognized": False,
            "person_id": None,
            "name": None,
            "relationship": "",
            "notes": "",
            "similarity": 0.0,
            "emotion": "neutral",
            "raw_emotion": "Neutral",
            "emotion_confidence": 0.0,
            "roboeyes_mood": "idle",
            "frames_analyzed": len(frames),
            "latency_ms": elapsed_ms,
        }

    avg_emb = np.mean(np.stack(embeddings, axis=0), axis=0).astype(np.float32)
    norm = float(np.linalg.norm(avg_emb))
    if norm > 1e-8:
        avg_emb = avg_emb / norm

    best_match = _match_embedding(avg_emb, enrolled_faces, threshold=match_threshold)
    recognized = bool(best_match and best_match.get("name"))

    # Weighted majority vote on emotion across frames (reduces single-frame webcam noise)
    weight_by_emotion: Counter[str] = Counter()
    for v in emotion_votes:
        weight_by_emotion[v["emotion"]] += float(v["confidence"])

    winning_emotion = weight_by_emotion.most_common(1)[0][0] if weight_by_emotion else "neutral"
    matching_votes = [v for v in emotion_votes if v["emotion"] == winning_emotion]
    avg_emo_conf = round(
        sum(float(v["confidence"]) for v in matching_votes) / max(1, len(matching_votes)),
        3,
    )
    raw_label = matching_votes[0]["raw_label"] if matching_votes else "Neutral"

    return {
        "face_detected": True,
        "face_count": max_faces,
        "recognized": recognized,
        "person_id": best_match.get("id") if recognized else None,
        "name": best_match.get("name") if recognized else None,
        "relationship": best_match.get("relationship", "") if recognized else "",
        "notes": best_match.get("notes", "") if recognized else "",
        "similarity": float(best_match.get("similarity", 0.0)) if best_match else 0.0,
        "emotion": winning_emotion,
        "raw_emotion": raw_label,
        "emotion_confidence": avg_emo_conf,
        "roboeyes_mood": EMOTION_TO_ROBOEYES.get(winning_emotion, "idle"),
        "frames_analyzed": len(frames),
        "latency_ms": elapsed_ms,
    }
