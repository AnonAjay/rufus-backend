"""
Read-only Windows Action Center notification watcher (`wpndatabase.db`).
Bridges incoming external Windows desktop toasts (WhatsApp, Discord, Mail, Chrome, etc.)
into Rufus's persistent notifications store -> SSE -> Desktop & Dynamic Island.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
import sqlite3
from typing import Any
import xml.etree.ElementTree as ET

from app.productivity.notifications_store import create_notification

logger = logging.getLogger(__name__)

_APP_NAME_MAP: tuple[tuple[str, str], ...] = (
    ("whatsapp", "WhatsApp"),
    ("discord", "Discord"),
    ("telegram", "Telegram"),
    ("slack", "Slack"),
    ("teams", "Teams"),
    ("outlook", "Outlook"),
    ("windowscommunicationsapps", "Mail"),
    ("chrome", "Chrome"),
    ("msedge", "Edge"),
    ("brave", "Brave"),
    ("firefox", "Firefox"),
    ("spotify", "Spotify"),
    ("yourphone", "Phone Link"),
    ("phoneexperiencehost", "Phone Link"),
    ("alarms", "Windows Clock"),
)

_IGNORED_APP_IDS = (
    "rufus",
    "windowsterminal",
    "microsoft.windows.explorer",
    "microsoft.visualstudio",
    "google.google-antigravity",
    "antigravity",
)

_last_toast_id: int | None = None


def _default_wpn_db_path() -> Path:
    local_app_data = os.environ.get("LOCALAPPDATA") or os.path.expandvars("%LOCALAPPDATA%")
    return Path(local_app_data) / "Microsoft" / "Windows" / "Notifications" / "wpndatabase.db"


def parse_toast_payload(payload: bytes | str | None) -> tuple[str, str]:
    """Extract (title, body) text lines from a Windows Toast XML payload."""
    if not payload:
        return "", ""
    try:
        raw = payload.decode("utf-8", errors="ignore") if isinstance(payload, (bytes, bytearray)) else str(payload)
        raw = raw.strip().lstrip("\ufeff")
        if "<toast" not in raw:
            return "", ""
        root = ET.fromstring(raw)
        lines = [
            " ".join((el.text or "").split())
            for el in root.iter("text")
            if (el.text or "").strip()
        ]
        if not lines:
            return "", ""
        title = lines[0][:120]
        body = " — ".join(lines[1:])[:300]
        return title, body
    except Exception:
        return "", ""


def friendly_app_label(primary_id: str | None) -> str:
    """Convert a Windows NotificationHandler PrimaryId into a clean short app name."""
    raw = (primary_id or "").strip()
    low = raw.lower()
    if not low:
        return "Windows"
    for key, label in _APP_NAME_MAP:
        if key in low:
            return label
    # Strip UWP family/App suffix like "AppId_xyz!App" or "Microsoft.Foo"
    base = raw.split("!")[0].split("_")[0]
    parts = [p for p in base.replace("\\", "/").split("/")[-1].split(".") if p and p.lower() != "app"]
    candidate = parts[-1] if parts else base
    return candidate[:32] or "Windows"


def _is_ignored_source(primary_id: str | None, title: str) -> bool:
    low_id = (primary_id or "").lower()
    low_title = (title or "").lower()
    if any(tok in low_id for tok in _IGNORED_APP_IDS):
        return True
    if "rufus focus" in low_title or "focus session ended" in low_title:
        return True
    return False


def poll_windows_notifications(db_path: Path | None = None) -> list[dict[str, Any]]:
    """
    Check Windows `wpndatabase.db` for newly arrived desktop toasts since the last cursor.
    Initializes cursor to current MAX(Id) on first call so startup never replays old alerts.
    """
    global _last_toast_id
    target = db_path or _default_wpn_db_path()
    if not target.exists():
        return []

    try:
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True, timeout=1.5)
        conn.row_factory = sqlite3.Row
    except Exception as exc:
        logger.debug("Unable to open Windows notification DB: %s", exc)
        return []

    try:
        if _last_toast_id is None:
            row = conn.execute("SELECT COALESCE(MAX(Id), 0) AS max_id FROM Notification").fetchone()
            _last_toast_id = int(row["max_id"]) if row else 0
            return []

        rows = conn.execute(
            """
            SELECT n.Id, h.PrimaryId, n.Payload
            FROM Notification n
            LEFT JOIN NotificationHandler h ON n.HandlerId = h.RecordId
            WHERE n.Id > ? AND n.Type = 'toast'
            ORDER BY n.Id ASC
            LIMIT 20
            """,
            (_last_toast_id,),
        ).fetchall()
    except Exception as exc:
        logger.debug("Windows notification query failed: %s", exc)
        return []
    finally:
        conn.close()

    created: list[dict[str, Any]] = []
    for row in rows:
        nid = int(row["Id"])
        if nid > _last_toast_id:
            _last_toast_id = nid
        primary_id = str(row["PrimaryId"] or "")
        title, body = parse_toast_payload(row["Payload"])
        if not title and not body:
            continue
        if _is_ignored_source(primary_id, title):
            continue

        app_label = friendly_app_label(primary_id)
        if title and app_label.lower() not in title.lower():
            final_title = f"{app_label}: {title}"
        else:
            final_title = title or app_label

        item = create_notification(
            kind="system",
            title=final_title,
            body=body,
            ref_id=f"win-toast-{nid}",
            action_tab="assistant",
        )
        created.append(item)

    return created


def reset_watcher_cursor(value: int | None = None) -> None:
    """Test helper to control the Windows toast polling cursor."""
    global _last_toast_id
    _last_toast_id = value
