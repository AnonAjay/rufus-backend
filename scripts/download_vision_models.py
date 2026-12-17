"""
Download and permanently cache Rufus local Vision & Emotion ONNX models
into `rufus-backend/models/vision/` (no runtime Hub/GitHub downloads required).

Models cached (~342 MB total):
  1. InsightFace `buffalo_l` (SCRFD `det_10g.onnx` + ArcFace ResNet50 `w600k_r50.onnx`)
     from https://github.com/deepinsight/insightface/releases/tag/v0.7
  2. HSEmotion `enet_b0_8_best_vgaf.onnx` (8-class AffectNet/VGAF facial expression)
     from https://github.com/av-savchenko/hsemotion-onnx

Usage:
    python scripts/download_vision_models.py
"""
from __future__ import annotations

import shutil
import sys
import urllib.request
import zipfile
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
VISION_DIR = BACKEND_DIR / "models" / "vision"
BUFFALO_DIR = VISION_DIR / "buffalo_l"
EMOTION_DIR = VISION_DIR / "emotion"

BUFFALO_ZIP_URL = "https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip"
EMOTION_ONNX_URLS = (
    "https://raw.githubusercontent.com/sb-ai-lab/EmotiEffLib/main/models/affectnet_emotions/onnx/enet_b0_8_best_vgaf.onnx",
    "https://raw.githubusercontent.com/av-savchenko/face-emotion-recognition/main/models/affectnet_emotions/onnx/enet_b0_8_best_vgaf.onnx",
    "https://github.com/sb-ai-lab/EmotiEffLib/raw/main/models/affectnet_emotions/onnx/enet_b0_8_best_vgaf.onnx",
    "https://huggingface.co/onnx-community/hsemotion/resolve/main/enet_b0_8_best_vgaf.onnx",
)
REQUIRED_BUFFALO_FILES = ("det_10g.onnx", "w600k_r50.onnx")
EMOTION_FILENAME = "enet_b0_8_best_vgaf.onnx"


def _download_with_progress(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_suffix(dest.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "Rufus-Desktop/1.0"})
    print(f"Downloading {url} -> {dest}")
    with urllib.request.urlopen(req, timeout=120) as resp, tmp_path.open("wb") as out:
        total = int(resp.headers.get("Content-Length") or 0)
        downloaded = 0
        last_pct = -1
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
            downloaded += len(chunk)
            if total > 0:
                pct = int(downloaded * 100 / total)
                if pct // 10 > last_pct // 10:
                    last_pct = pct
                    mb_done = downloaded / (1024 * 1024)
                    mb_tot = total / (1024 * 1024)
                    print(f"  {pct}% ({mb_done:.1f} / {mb_tot:.1f} MB)")
    shutil.move(str(tmp_path), str(dest))


def ensure_buffalo_l() -> Path:
    BUFFALO_DIR.mkdir(parents=True, exist_ok=True)
    if all((BUFFALO_DIR / name).exists() for name in REQUIRED_BUFFALO_FILES):
        print(f"[OK] buffalo_l ONNX models already cached at {BUFFALO_DIR}")
        return BUFFALO_DIR

    zip_path = VISION_DIR / "buffalo_l.zip"
    if not zip_path.exists():
        _download_with_progress(BUFFALO_ZIP_URL, zip_path)

    print(f"Extracting {zip_path} -> {BUFFALO_DIR}")
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            if member.is_dir():
                continue
            fname = Path(member.filename).name
            if not fname.endswith(".onnx"):
                continue
            target = BUFFALO_DIR / fname
            with zf.open(member) as src, target.open("wb") as dst:
                shutil.copyfileobj(src, dst)

    zip_path.unlink(missing_ok=True)
    for name in REQUIRED_BUFFALO_FILES:
        if not (BUFFALO_DIR / name).exists():
            raise RuntimeError(f"Expected {name} inside buffalo_l archive, but it was missing.")
    print(f"[OK] buffalo_l cached cleanly in {BUFFALO_DIR}")
    return BUFFALO_DIR


def ensure_emotion_model() -> Path:
    EMOTION_DIR.mkdir(parents=True, exist_ok=True)
    dest = EMOTION_DIR / EMOTION_FILENAME
    if dest.exists() and dest.stat().st_size > 1_000_000:
        print(f"[OK] Emotion ONNX model already cached at {dest}")
        return dest

    last_exc: Exception | None = None
    for url in EMOTION_ONNX_URLS:
        try:
            _download_with_progress(url, dest)
            print(f"[OK] Emotion model cached cleanly at {dest}")
            return dest
        except Exception as exc:
            last_exc = exc
            print(f"  Mirror failed ({url}): {exc}")
    raise RuntimeError(f"Could not download {EMOTION_FILENAME} from any mirror: {last_exc}")


def main() -> int:
    VISION_DIR.mkdir(parents=True, exist_ok=True)
    ensure_buffalo_l()
    ensure_emotion_model()
    print("\nAll Rufus Vision & Emotion ONNX models are permanently cached locally.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
