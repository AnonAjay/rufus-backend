"""
Folder-based Known Faces Store (`data/known_faces/`).

Layout:
  data/known_faces/
    menu.json                 # Human-readable manifest (name, folder, relationship, description)
    tarun/
      profile.json            # Person metadata & observation timestamps
      ref_01.jpg              # Saved face reference photo(s)

Embeddings stay pre-computed inside `rufus_memory.db` (`known_faces` table) for
millisecond cosine matching at query time, while `sync_directory_to_db()` lets users
drop folders/photos or edit `profile.json` directly on disk and pick them up cleanly.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import shutil
from typing import Any

import cv2
import numpy as np

from app.agent.hybrid_memory import hybrid_memory
from app.config import BASE_DIR
from app.vision.engine import enroll_person_from_images

logger = logging.getLogger(__name__)

KNOWN_FACES_DIR = BASE_DIR / "data" / "known_faces"
MENU_FILE = KNOWN_FACES_DIR / "menu.json"
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _slugify(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return slug or "person"


def _ensure_root() -> None:
    KNOWN_FACES_DIR.mkdir(parents=True, exist_ok=True)
    if not MENU_FILE.exists():
        MENU_FILE.write_text(json.dumps({"people": []}, indent=2), encoding="utf-8")


def _list_folder_images(person_dir: Path) -> list[Path]:
    if not person_dir.exists() or not person_dir.is_dir():
        return []
    return sorted(
        p
        for p in person_dir.iterdir()
        if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    )


def rebuild_menu_json() -> dict[str, Any]:
    """Scan all `data/known_faces/<slug>/profile.json` folders and rewrite `menu.json`."""
    _ensure_root()
    entries: list[dict[str, Any]] = []
    for sub in sorted(KNOWN_FACES_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not sub.is_dir():
            continue
        prof_path = sub / "profile.json"
        if prof_path.exists():
            try:
                prof = json.loads(prof_path.read_text(encoding="utf-8"))
            except Exception:
                prof = {}
        else:
            prof = {}
        images = _list_folder_images(sub)
        name = str(prof.get("name") or sub.name.replace("-", " ").title()).strip()
        rel = str(prof.get("relationship") or "").strip()
        desc = str(prof.get("description") or prof.get("notes") or "").strip()
        entries.append(
            {
                "id": str(prof.get("id") or ""),
                "name": name,
                "folder": sub.name,
                "relationship": rel,
                "description": desc,
                "photos": [p.name for p in images],
                "last_emotion": str(prof.get("last_emotion") or "neutral"),
                "last_seen_at": prof.get("last_seen_at"),
                "updated_at": str(prof.get("updated_at") or _now_iso()),
            }
        )
    manifest = {"updated_at": _now_iso(), "count": len(entries), "people": entries}
    MENU_FILE.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def save_enrolled_folder(
    *,
    name: str,
    relationship: str,
    description: str,
    images_bgr: list[np.ndarray],
    embedding_vec: np.ndarray,
    thumbnail_b64: str,
) -> dict[str, Any]:
    """Persist reference image(s), `profile.json`, `menu.json`, and SQLite embedding together."""
    _ensure_root()
    slug = _slugify(name)
    person_dir = KNOWN_FACES_DIR / slug
    person_dir.mkdir(parents=True, exist_ok=True)

    existing_imgs = _list_folder_images(person_dir)
    next_idx = len(existing_imgs) + 1
    saved_files: list[str] = [p.name for p in existing_imgs]
    for img in images_bgr:
        fname = f"ref_{next_idx:02d}.jpg"
        out_path = person_dir / fname
        cv2.imwrite(str(out_path), img, [cv2.IMWRITE_JPEG_QUALITY, 90])
        saved_files.append(fname)
        next_idx += 1

    # Recompute averaged embedding across ALL photos currently in the person's folder
    all_imgs: list[np.ndarray] = []
    for p in _list_folder_images(person_dir):
        loaded = cv2.imread(str(p), cv2.IMREAD_COLOR)
        if loaded is not None and loaded.size > 0:
            all_imgs.append(loaded)

    final_emb = embedding_vec
    if len(all_imgs) > len(images_bgr):
        try:
            final_emb, _ = enroll_person_from_images(all_imgs)
        except Exception as exc:
            logger.warning("Multi-photo re-average fallback to current capture for %s: %s", name, exc)

    face = hybrid_memory.upsert_known_face(
        name=name,
        relationship=relationship,
        notes=description,
        embedding_blob=final_emb.astype(np.float32).tobytes(),
        thumbnail_b64=thumbnail_b64,
    )

    profile = {
        "id": face["id"],
        "name": face["name"],
        "folder": slug,
        "relationship": face["relationship"],
        "description": face["notes"],
        "photos": saved_files,
        "last_emotion": face.get("last_emotion", "neutral"),
        "last_seen_at": face.get("last_seen_at"),
        "updated_at": face["updated_at"],
    }
    (person_dir / "profile.json").write_text(json.dumps(profile, indent=2), encoding="utf-8")
    rebuild_menu_json()
    return {**face, "folder": slug, "photos": saved_files}


def update_folder_profile(
    face_id: str,
    *,
    name: str | None = None,
    relationship: str | None = None,
    description: str | None = None,
) -> dict[str, Any] | None:
    updated = hybrid_memory.update_known_face_profile(
        face_id,
        name=name,
        relationship=relationship,
        notes=description,
    )
    if not updated:
        return None
    _ensure_root()

    # Locate matching folder by id or name slug
    target_dir: Path | None = None
    for sub in KNOWN_FACES_DIR.iterdir():
        if not sub.is_dir():
            continue
        prof_path = sub / "profile.json"
        if prof_path.exists():
            try:
                prof = json.loads(prof_path.read_text(encoding="utf-8"))
                if prof.get("id") == face_id:
                    target_dir = sub
                    break
            except Exception:
                pass
    if target_dir is None:
        target_dir = KNOWN_FACES_DIR / _slugify(updated["name"])
        target_dir.mkdir(parents=True, exist_ok=True)

    new_slug = _slugify(updated["name"])
    if target_dir.name != new_slug and not (KNOWN_FACES_DIR / new_slug).exists():
        renamed_dir = KNOWN_FACES_DIR / new_slug
        target_dir.rename(renamed_dir)
        target_dir = renamed_dir

    profile = {
        "id": updated["id"],
        "name": updated["name"],
        "folder": target_dir.name,
        "relationship": updated["relationship"],
        "description": updated["notes"],
        "photos": [p.name for p in _list_folder_images(target_dir)],
        "last_emotion": updated.get("last_emotion", "neutral"),
        "last_seen_at": updated.get("last_seen_at"),
        "updated_at": updated["updated_at"],
    }
    (target_dir / "profile.json").write_text(json.dumps(profile, indent=2), encoding="utf-8")
    rebuild_menu_json()
    return {**updated, "folder": target_dir.name}


def delete_enrolled_folder(face_id: str) -> bool:
    faces = hybrid_memory.list_known_faces(include_blobs=False)
    target_name = next((f["name"] for f in faces if f["id"] == face_id), None)
    deleted = hybrid_memory.delete_known_face(face_id)
    if not deleted:
        return False

    _ensure_root()
    for sub in list(KNOWN_FACES_DIR.iterdir()):
        if not sub.is_dir():
            continue
        prof_path = sub / "profile.json"
        matched = False
        if prof_path.exists():
            try:
                prof = json.loads(prof_path.read_text(encoding="utf-8"))
                matched = prof.get("id") == face_id
            except Exception:
                pass
        if not matched and target_name and sub.name == _slugify(target_name):
            matched = True
        if matched:
            shutil.rmtree(sub, ignore_errors=True)
            break

    rebuild_menu_json()
    return True


def record_face_observation(face_id: str, emotion: str) -> None:
    hybrid_memory.update_known_face_observation(face_id, emotion)
    if not KNOWN_FACES_DIR.exists():
        return
    now = _now_iso()
    for sub in KNOWN_FACES_DIR.iterdir():
        if not sub.is_dir():
            continue
        prof_path = sub / "profile.json"
        if not prof_path.exists():
            continue
        try:
            prof = json.loads(prof_path.read_text(encoding="utf-8"))
            if prof.get("id") == face_id:
                prof["last_emotion"] = emotion
                prof["last_seen_at"] = now
                prof["updated_at"] = now
                prof_path.write_text(json.dumps(prof, indent=2), encoding="utf-8")
                rebuild_menu_json()
                return
        except Exception:
            pass


def sync_directory_to_db() -> list[dict[str, Any]]:
    """
    Sync manually added/edited subfolders in `data/known_faces/` into `rufus_memory.db`
    and rewrite `menu.json`, then return clean UI face records.
    """
    import base64

    _ensure_root()
    db_by_name = {
        str(f["name"]).strip().lower(): f
        for f in hybrid_memory.list_known_faces(include_blobs=False)
    }

    for sub in sorted(KNOWN_FACES_DIR.iterdir(), key=lambda p: p.name.lower()):
        if not sub.is_dir():
            continue
        images = _list_folder_images(sub)
        prof_path = sub / "profile.json"
        prof: dict[str, Any] = {}
        if prof_path.exists():
            try:
                prof = json.loads(prof_path.read_text(encoding="utf-8"))
            except Exception:
                prof = {}

        name = str(prof.get("name") or sub.name.replace("-", " ").title()).strip()
        rel = str(prof.get("relationship") or "").strip()
        desc = str(prof.get("description") or prof.get("notes") or "").strip()
        db_match = db_by_name.get(name.lower())

        # Compute embeddings only if new folder on disk isn't in DB yet (or description changed)
        if db_match is None and images:
            loaded = [cv2.imread(str(p), cv2.IMREAD_COLOR) for p in images]
            valid = [img for img in loaded if img is not None and img.size > 0]
            if valid:
                try:
                    mean_emb, thumb_bytes = enroll_person_from_images(valid)
                    thumb_b64 = base64.b64encode(thumb_bytes).decode("ascii") if thumb_bytes else ""
                    saved = hybrid_memory.upsert_known_face(
                        name=name,
                        relationship=rel,
                        notes=desc,
                        embedding_blob=mean_emb.astype(np.float32).tobytes(),
                        thumbnail_b64=thumb_b64,
                    )
                    prof = {
                        "id": saved["id"],
                        "name": saved["name"],
                        "folder": sub.name,
                        "relationship": saved["relationship"],
                        "description": saved["notes"],
                        "photos": [p.name for p in images],
                        "last_emotion": saved.get("last_emotion", "neutral"),
                        "last_seen_at": saved.get("last_seen_at"),
                        "updated_at": saved["updated_at"],
                    }
                    prof_path.write_text(json.dumps(prof, indent=2), encoding="utf-8")
                except Exception as exc:
                    logger.warning("Skipping manual folder %s during vision sync: %s", sub.name, exc)
        elif db_match is not None and (
            rel != (db_match.get("relationship") or "") or desc != (db_match.get("notes") or "")
        ):
            hybrid_memory.update_known_face_profile(
                db_match["id"],
                name=name,
                relationship=rel,
                notes=desc,
            )

    rebuild_menu_json()
    folders_by_name = {}
    for sub in KNOWN_FACES_DIR.iterdir():
        if sub.is_dir():
            folders_by_name[sub.name] = [p.name for p in _list_folder_images(sub)]

    faces = hybrid_memory.list_known_faces(include_blobs=False)
    for f in faces:
        slug = _slugify(f["name"])
        f["folder"] = slug
        f["photos"] = folders_by_name.get(slug, [])
    return faces
