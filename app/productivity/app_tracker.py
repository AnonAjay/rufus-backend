"""
Privacy-preserving Windows foreground application tracker for active focus sessions.
Samples ONLY executable names (never window titles or browser URLs) every 5s while timer is running.
"""
import asyncio
import ctypes
from ctypes import wintypes
from datetime import datetime, timezone
import logging
from pathlib import Path
import time

from app.notifications.push import notify_windows_for_alerts
from app.productivity.notifications_store import get_dnd_enabled, notification_hub
from app.productivity.planner_store import pop_due_reminders
from app.productivity.store import _connect as _productivity_connect, get_timer_state, record_app_usage_tick
from app.productivity.windows_notifications import poll_windows_notifications

logger = logging.getLogger(__name__)

PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_APP_CATALOG: dict[str, tuple[str, str, str]] = {
    "code.exe": ("Visual Studio Code", "editor", "#007ACC"),
    "cursor.exe": ("Cursor", "editor", "#A855F7"),
    "antigravity.exe": ("Antigravity IDE", "ai", "#22D3EE"),
    "chrome.exe": ("Google Chrome", "browser", "#3B82F6"),
    "msedge.exe": ("Microsoft Edge", "browser", "#0EA5E9"),
    "brave.exe": ("Brave", "browser", "#FB923C"),
    "firefox.exe": ("Firefox", "browser", "#F97316"),
    "windowsterminal.exe": ("Terminal", "terminal", "#A855F7"),
    "powershell.exe": ("PowerShell", "terminal", "#8B5CF6"),
    "pwsh.exe": ("PowerShell", "terminal", "#8B5CF6"),
    "cmd.exe": ("Command Prompt", "terminal", "#94A3B8"),
    "spotify.exe": ("Spotify", "media", "#1DB954"),
    "whatsapp.exe": ("WhatsApp", "other", "#25D366"),
    "whatsapp.root.exe": ("WhatsApp", "other", "#25D366"),
    "discord.exe": ("Discord", "other", "#5865F2"),
    "explorer.exe": ("Explorer", "other", "#FBBF24"),
}

_BROWSER_EXES = {"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe", "opera.exe", "arc.exe"}

# Matched in memory only when active app is a browser; raw page titles/URLs are never stored.
_BROWSER_SITE_ALLOWLIST: tuple[tuple[str, str, str, str, str], ...] = (
    ("youtube", "youtube", "YouTube", "media", "#FF0000"),
    ("github", "github", "GitHub", "editor", "#E2E8F0"),
    ("chatgpt", "chatgpt", "ChatGPT", "ai", "#10B981"),
    ("claude", "claude", "Claude", "ai", "#D97706"),
    ("stack overflow", "stackoverflow", "Stack Overflow", "editor", "#F59E0B"),
    ("spotify", "spotify", "Spotify", "media", "#1DB954"),
    ("whatsapp", "whatsapp", "WhatsApp", "other", "#25D366"),
    ("localhost", "localhost", "Localhost", "editor", "#22D3EE"),
)

_IGNORED_EXES = {
    "lockapp.exe",
    "shellexperiencehost.exe",
    "searchhost.exe",
    "startmenuexperiencehost.exe",
    "applicationframehost.exe",
    "idle",
}


def classify_executable(exe_name: str, window_title: str = "") -> tuple[str, str, str, str] | None:
    clean = (exe_name or "").strip().lower()
    if not clean or clean in _IGNORED_EXES:
        return None
    if clean in _BROWSER_EXES and window_title:
        title_lower = window_title.lower()
        for keyword, site_key, site_name, site_cat, site_color in _BROWSER_SITE_ALLOWLIST:
            if keyword in title_lower:
                return site_key, site_name, site_cat, site_color
    if clean in _APP_CATALOG:
        display, cat, color = _APP_CATALOG[clean]
        return clean, display, cat, color
    stem = Path(clean).stem.replace("_", " ").replace("-", " ").strip()
    display = stem.title() if stem else clean
    return clean, display, "other", "#94A3B8"


def get_foreground_app_info() -> tuple[str, str, str, str] | None:
    """Return (app_key, display_name, category, color) for the foreground Windows process, or None."""
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return None
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return None
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not handle:
            return None
        try:
            buf_size = wintypes.DWORD(512)
            buf = ctypes.create_unicode_buffer(512)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_size)):
                return None
            exe_name = Path(buf.value).name
            title = ""
            if exe_name.lower() in _BROWSER_EXES:
                t_buf = ctypes.create_unicode_buffer(256)
                if user32.GetWindowTextW(hwnd, t_buf, 256) > 0:
                    title = t_buf.value
            return classify_executable(exe_name, window_title=title)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


def get_next_wakeup_seconds(max_interval: float = 5.0) -> float:
    """Sleep up to max_interval, waking early on the earliest active timer end or reminder deadline."""
    now = time.time()
    best = max_interval
    try:
        with _productivity_connect() as conn:
            t_row = conn.execute("SELECT mode, ends_at FROM active_timer WHERE id = 1").fetchone()
            if t_row and t_row["mode"] == "running" and float(t_row["ends_at"] or 0) > 0:
                best = min(best, max(0.05, float(t_row["ends_at"]) - now))
            try:
                now_iso = datetime.now(timezone.utc).isoformat()
                r_row = conn.execute(
                    """
                    SELECT remind_at FROM tasks
                    WHERE done = 0 AND remind_at != '' AND notified = 0 AND remind_at > ?
                    ORDER BY remind_at ASC LIMIT 1
                    """,
                    (now_iso,),
                ).fetchone()
                if r_row and r_row["remind_at"]:
                    due_epoch = datetime.fromisoformat(str(r_row["remind_at"])).timestamp()
                    best = min(best, max(0.05, due_epoch - now))
            except Exception:
                # tasks table may not be initialized yet if only timer endpoints were used
                pass
    except Exception:
        return max_interval
    return max(0.05, min(max_interval, best))


async def focus_usage_loop(interval_seconds: float = 2.5) -> None:
    """Reconcile timer completion, due reminders, Windows toasts, notifications SSE, and foreground app usage."""
    wake_event = notification_hub.bind_loop(asyncio.get_running_loop())
    last_app_sample_ts = time.time()
    while True:
        try:
            pop_due_reminders()
            poll_windows_notifications()
            state = get_timer_state()
            now = time.time()
            if state.get("mode") == "running":
                delta = int(round(now - last_app_sample_ts))
                if delta >= 1:
                    info = get_foreground_app_info()
                    if info:
                        app_key, display_name, category, color = info
                        record_app_usage_tick(
                            app_key,
                            display_name,
                            category,
                            seconds_delta=min(delta, int(interval_seconds * 2)),
                            color=color,
                        )
                    last_app_sample_ts = now
            else:
                last_app_sample_ts = now
            new_notifs = notification_hub.flush_from_db()
            if new_notifs:
                from app.devices.robot_router import notify_robot_for_alerts

                notify_robot_for_alerts(new_notifs)
                notify_windows_for_alerts(new_notifs, dnd_enabled=get_dnd_enabled())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Focus usage loop tick error: %s", exc)
        sleep_for = get_next_wakeup_seconds(interval_seconds)
        try:
            await asyncio.wait_for(wake_event.wait(), timeout=sleep_for)
            wake_event.clear()
        except asyncio.TimeoutError:
            pass
