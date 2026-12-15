"""
Privacy-preserving Windows foreground application tracker for active focus sessions.
Samples ONLY executable names (never window titles or browser URLs) every 5s while timer is running.
"""
import asyncio
import ctypes
from ctypes import wintypes
import logging
from pathlib import Path

from app.productivity.planner_store import pop_due_reminders
from app.productivity.store import get_timer_state, record_app_usage_tick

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


async def focus_usage_loop(interval_seconds: float = 5.0) -> None:
    """Reconcile timer completion, due reminders, and accumulate active app usage while timer runs."""
    while True:
        try:
            pop_due_reminders()
            state = get_timer_state()
            if state.get("mode") == "running":
                info = get_foreground_app_info()
                if info:
                    app_key, display_name, category, color = info
                    record_app_usage_tick(
                        app_key,
                        display_name,
                        category,
                        seconds_delta=int(interval_seconds),
                        color=color,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Focus usage loop tick error: %s", exc)
        await asyncio.sleep(interval_seconds)
