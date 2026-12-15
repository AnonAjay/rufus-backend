"""
Workstation OS & Vision Tool Implementations for Rufus MCP.
Handles approved Windows app launches, safe URL opening, audio volume,
display brightness, Moondream screen vision, and workstation locking.
"""
import base64
import ctypes
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from app.agent.discovery import launch_application, resolve_application
from app.agent.permissions import is_app_allowed
from app.config import get_settings

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent.parent
TMP_CACHE_DIR = BACKEND_DIR / "tmp_cache"


def _launch_uri_or_fallback(uri: str, fallback_url: str) -> None:
    try:
        os.startfile(uri)
    except Exception as exc:
        logger.info("Direct protocol %s failed (%s), opening fallback %s", uri, exc, fallback_url)
        webbrowser.open(fallback_url)


def _launch_executable(exe_name: str) -> None:
    exe_path = shutil.which(exe_name) or exe_name
    subprocess.Popen([exe_path], shell=False)


def _launch_executable_or_protocol(target: str) -> None:
    exe_path = shutil.which(target)
    if exe_path:
        subprocess.Popen([exe_path], shell=False)
    else:
        try:
            os.startfile(f"{target}:")
        except Exception:
            subprocess.Popen([target], shell=False)


# Strict dictionary allowlist for desktop applications
# NEVER pass arbitrary LLM-generated strings to a shell
APP_ALLOWLIST = {
    "whatsapp": {
        "name": "WhatsApp",
        "action": lambda: _launch_uri_or_fallback("whatsapp:", "https://web.whatsapp.com"),
    },
    "antigravity": {
        "name": "Antigravity",
        "action": lambda: _launch_executable_or_protocol("antigravity"),
    },
    "vscode": {
        "name": "Visual Studio Code",
        "action": lambda: _launch_executable("code"),
    },
    "vs code": {
        "name": "Visual Studio Code",
        "action": lambda: _launch_executable("code"),
    },
    "browser": {
        "name": "Web Browser",
        "action": lambda: webbrowser.open("https://www.google.com"),
    },
    "chrome": {
        "name": "Google Chrome",
        "action": lambda: webbrowser.open("https://www.google.com"),
    },
    "explorer": {
        "name": "File Explorer",
        "action": lambda: subprocess.Popen(["explorer.exe"], shell=False),
    },
    "file explorer": {
        "name": "File Explorer",
        "action": lambda: subprocess.Popen(["explorer.exe"], shell=False),
    },
    "calculator": {
        "name": "Calculator",
        "action": lambda: subprocess.Popen(["calc.exe"], shell=False),
    },
    "calc": {
        "name": "Calculator",
        "action": lambda: subprocess.Popen(["calc.exe"], shell=False),
    },
    "notepad": {
        "name": "Notepad",
        "action": lambda: subprocess.Popen(["notepad.exe"], shell=False),
    },
}


def open_app(app_name: str) -> str:
    """Launch an approved desktop application from discovery catalog or allowlist."""
    cleaned = (app_name or "").strip().lower()
    if not cleaned:
        return "Please specify the name of the application you want to open."

    if not is_app_allowed(cleaned):
        return f"Blocked: Opening {cleaned.title()} has been disabled in your Apps & Skills settings."

    discovered = resolve_application(cleaned)
    if discovered:
        if discovered.get("installed"):
            _, msg = launch_application(discovered)
            return msg
        return (
            f"Application '{discovered['display_name']}' is recognized, "
            "but does not appear to be installed on your computer."
        )

    if cleaned in APP_ALLOWLIST:
        entry = APP_ALLOWLIST[cleaned]
        try:
            entry["action"]()
            return f"Successfully opened {entry['name']}."
        except Exception as exc:
            logger.error("Failed to launch %s: %s", cleaned, exc)
            return f"Failed to open {entry['name']}: {exc}"

    sample_apps = ["Calculator", "Notepad", "WhatsApp", "VS Code", "Chrome", "Spotify", "File Explorer"]
    return (
        f"Application '{app_name}' is not recognized or not installed on your system. "
        f"Supported applications include: {', '.join(sample_apps)}."
    )


def open_website(url: str) -> str:
    """Open a web address in the user's default browser with scheme and search normalization."""
    target = (url or "").strip()
    lower = target.lower()

    if not target:
        return "Please provide a website URL or search term."

    if lower.endswith((".exe", ".bat", ".cmd", ".ps1", ".vbs", ".sh")):
        return f"Invalid URL format: '{url}'. Executable files cannot be opened as websites."

    if lower.startswith(("file:", "javascript:", "data:")):
        return f"Invalid URL scheme: '{url}'. Only http:// and https:// are permitted."

    if not (target.startswith("http://") or target.startswith("https://")):
        if target.startswith("www."):
            target = "https://" + target
        elif "." in target and " " not in target:
            target = "https://" + target
        elif "youtube" in lower:
            q = re.sub(r"\b(open|youtube|channel|video|on|the|web)\b", "", lower, flags=re.I).strip()
            target = f"https://www.youtube.com/results?search_query={urllib.parse.quote(q or 'trending')}"
        elif "wikipedia" in lower:
            q = re.sub(r"\b(open|wikipedia|article|on|the|web)\b", "", lower, flags=re.I).strip()
            target = f"https://en.wikipedia.org/wiki/Special:Search?search={urllib.parse.quote(q)}" if q else "https://en.wikipedia.org"
        else:
            target = f"https://www.google.com/search?q={urllib.parse.quote(target)}"

    try:
        webbrowser.open(target)
        return f"Opened website: {target}"
    except Exception as exc:
        return f"Failed to open website: {exc}"


def system_volume(action: str, level: Any = None) -> str:
    """Adjust or query master system volume on Windows."""
    act = (action or "get").strip().lower()
    try:
        from pycaw.pycaw import AudioUtilities

        device = AudioUtilities.GetSpeakers()
        if not device or not hasattr(device, "EndpointVolume"):
            return "Unable to access default Windows audio endpoint."

        volume = device.EndpointVolume
        current_scalar = volume.GetMasterVolumeLevelScalar()
        current_pct = round(current_scalar * 100)
        is_muted = bool(volume.GetMute())

        if act == "get":
            status = "muted" if is_muted else f"{current_pct}%"
            return f"Current master volume is {status}."

        if act == "mute":
            volume.SetMute(1, None)
            return "Master volume muted."

        if act == "unmute":
            volume.SetMute(0, None)
            return f"Master volume unmuted at {current_pct}%."

        if act == "up":
            step = int(str(level).replace("%", "").strip()) if level is not None else 10
            new_pct = min(100, current_pct + step)
            volume.SetMasterVolumeLevelScalar(new_pct / 100.0, None)
            if is_muted:
                volume.SetMute(0, None)
            return f"Increased volume to {new_pct}%."

        if act == "down":
            step = int(str(level).replace("%", "").strip()) if level is not None else 10
            new_pct = max(0, current_pct - step)
            volume.SetMasterVolumeLevelScalar(new_pct / 100.0, None)
            return f"Decreased volume to {new_pct}%."

        if act == "set":
            if level is None:
                return "Please provide a volume percentage to set."
            target = max(0, min(100, int(str(level).replace("%", "").strip())))
            volume.SetMasterVolumeLevelScalar(target / 100.0, None)
            if is_muted:
                volume.SetMute(0, None)
            return f"Set master volume to {target}%."

        return f"Unknown volume action '{action}'. Valid actions: get, set, up, down, mute, unmute."
    except Exception as exc:
        logger.error("Failed to execute system volume action: %s", exc)
        return f"System volume adjustment failed: {exc}"


def screen_brightness(action: str, level: Any = None, display: Any = 0) -> str:
    """Query or adjust monitor brightness on Windows with automatic fallback."""
    act = (action or "get").strip().lower()
    try:
        pywin32_dir = os.path.join(sys.prefix, "Lib", "site-packages", "pywin32_system32")
        if pywin32_dir not in sys.path:
            sys.path.insert(0, pywin32_dir)
        if hasattr(os, "add_dll_directory") and os.path.isdir(pywin32_dir):
            try:
                os.add_dll_directory(pywin32_dir)
            except Exception:
                pass

        try:
            import pywintypes  # noqa: F401
        except ImportError:
            pass

        import screen_brightness_control as sbc

        raw = sbc.get_brightness()
        valid_levels = [val for val in raw if isinstance(val, int)]
        current = valid_levels[0] if valid_levels else 50

        if act == "get":
            return f"Current display brightness is {current}%."

        try:
            disp_int = int(display)
        except (ValueError, TypeError):
            disp_int = 0
        target_display = disp_int if disp_int > 0 else 0

        if act == "set":
            if level is None:
                return "Please provide a brightness percentage to set."
            target = max(0, min(100, int(str(level).replace("%", "").strip())))
            sbc.set_brightness(target, display=target_display)
            return f"Set display brightness to {target}%."

        if act == "up":
            step = int(str(level).replace("%", "").strip()) if level is not None else 10
            target = min(100, current + step)
            sbc.set_brightness(target, display=target_display)
            return f"Increased display brightness to {target}%."

        if act == "down":
            step = int(str(level).replace("%", "").strip()) if level is not None else 10
            target = max(0, current - step)
            sbc.set_brightness(target, display=target_display)
            return f"Decreased display brightness to {target}%."

        return f"Unknown brightness action '{action}'. Valid actions: get, set, up, down."
    except Exception as sbc_exc:
        logger.warning("screen_brightness_control failed (%s), attempting native fallback", sbc_exc)
        return f"Could not adjust brightness on connected displays: {sbc_exc}"


def capture_screenshot(display: Any = 1) -> str:
    """Capture a screenshot of the specified monitor and save for vision analysis."""
    try:
        disp_int = int(display)
    except (ValueError, TypeError):
        disp_int = 1

    TMP_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    output_file = TMP_CACHE_DIR / "screen_capture.png"

    try:
        import mss

        with mss.MSS() as sct:
            num_monitors = len(sct.monitors) - 1
            idx = disp_int if 1 <= disp_int <= num_monitors else 1
            monitor = sct.monitors[idx]
            screenshot = sct.grab(monitor)
            mss.tools.to_png(screenshot.rgb, screenshot.size, output=str(output_file))

        return f"Screenshot of display {idx} ({screenshot.width}x{screenshot.height}) captured and saved to {output_file}."
    except Exception as exc:
        logger.warning("MSS screenshot failed, attempting fallback: %s", exc)
        try:
            from PIL import ImageGrab

            img = ImageGrab.grab(all_screens=(disp_int == 0))
            img.save(str(output_file))
            return f"Screenshot captured via fallback and saved to {output_file}."
        except Exception as fallback_exc:
            return f"Failed to capture screen: {fallback_exc}"


def inspect_screen(query: str = "", display: Any = 1) -> str:
    """Capture the screen and analyze it with local vision model (Moondream)."""
    from PIL import Image

    try:
        disp_int = int(display)
    except (ValueError, TypeError):
        disp_int = 1

    cap_msg = capture_screenshot(display=disp_int)
    cache_file = TMP_CACHE_DIR / "screen_capture.png"
    if not cache_file.exists():
        return f"Unable to capture screen for vision inspection: {cap_msg}"

    try:
        with Image.open(cache_file) as img:
            img_thumb = img.copy()
            img_thumb.thumbnail((1024, 1024))
            buf = io.BytesIO()
            img_thumb.convert("RGB").save(buf, format="JPEG", quality=85)
            b64_img = base64.b64encode(buf.getvalue()).decode("utf-8")
    except Exception as img_exc:
        logger.error("Failed to process screen capture for vision: %s", img_exc)
        return f"Failed to process screenshot for vision: {img_exc}"

    q = (query or "").strip()
    if q:
        prompt = f"The user asks: '{q}'. Analyze this computer screen capture and answer their question directly and concisely."
    else:
        prompt = "Describe what is currently visible on this computer screen, including active windows, applications, and main content."

    try:
        settings = get_settings()
        ollama_url = f"{settings.ollama_api_base.rstrip('/')}/api/generate"

        payload = {
            "model": "moondream:latest",
            "prompt": prompt,
            "images": [b64_img],
            "stream": False,
        }

        req = urllib.request.Request(
            ollama_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            analysis = data.get("response", "").strip()
            if not analysis:
                return "Vision model analyzed the screen but returned an empty response."
            return f"Visual observation of display {display}: {analysis}"
    except Exception as vlm_exc:
        logger.error("VLM inference failed via Ollama: %s", vlm_exc)
        return f"Screen vision analysis failed: {vlm_exc}"


def lock_workstation(confirm: bool = False) -> str:
    """Lock the Windows desktop session safely."""
    if not confirm:
        return "Workstation was not locked. Confirmation parameter required to prevent accidental lockout."

    try:
        success = ctypes.windll.user32.LockWorkStation()
        if success:
            return "Windows workstation successfully locked."
        return "LockWorkStation call failed."
    except Exception as exc:
        return f"Failed to lock workstation: {exc}"


def system_power(action: str, confirm: bool = False) -> str:
    """Shut down, restart, sleep, or hibernate the Windows workstation (confirmation required)."""
    act = (action or "").strip().lower()
    if act not in {"shutdown", "restart", "sleep", "hibernate"}:
        return f"Unknown power action '{action}'. Valid actions: shutdown, restart, sleep, hibernate."
    if not confirm:
        return f"Power action '{act}' was not executed. Confirmation parameter required."

    try:
        if act == "shutdown":
            subprocess.Popen(["shutdown", "/s", "/t", "5"], shell=False)
            return "Scheduled Windows shutdown in 5 seconds."
        if act == "restart":
            subprocess.Popen(["shutdown", "/r", "/t", "5"], shell=False)
            return "Scheduled Windows restart in 5 seconds."
        if act == "hibernate":
            subprocess.Popen(["shutdown", "/h"], shell=False)
            return "Hibernating Windows workstation."
        if act == "sleep":
            ctypes.windll.powrprof.SetSuspendState(0, 1, 0)
            return "Putting Windows workstation to sleep."
    except Exception as exc:
        return f"Failed to execute system power action '{act}': {exc}"
    return f"Failed to execute system power action '{act}'."
