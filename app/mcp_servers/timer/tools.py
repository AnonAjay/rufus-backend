"""
Timer MCP Tool Implementation for Rufus.
Operates on the single active timer row in data/productivity.db.
"""
from datetime import datetime
import os
from zoneinfo import ZoneInfo

from app.productivity.store import (
    add_timer_seconds,
    get_timer_analytics,
    get_timer_state,
    pause_timer,
    reset_timer,
    resume_timer,
    start_timer,
)


def _format_hms(seconds: int) -> str:
    secs = max(0, int(seconds))
    hrs, rem = divmod(secs, 3600)
    mins, rem_secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs}h {mins}m {rem_secs}s"
    if mins > 0:
        return f"{mins}m {rem_secs}s" if rem_secs else f"{mins}m"
    return f"{rem_secs}s"


def timer_control(
    action: str,
    duration_minutes: int = 0,
    duration_seconds: int = 0,
    label: str = "",
) -> str:
    """Start, pause, resume, add time to, or stop/reset the single active focus timer."""
    act = (action or "").strip().lower()
    total_secs = max(0, int(duration_minutes or 0) * 60 + int(duration_seconds or 0))
    clean_label = (label or "").strip()

    if act == "start":
        current = get_timer_state()
        secs = total_secs if total_secs > 0 else int(current.get("total_seconds") or 1500)
        had_running = current.get("mode") in {"running", "paused"}
        updated = start_timer(duration_seconds=secs, label=clean_label or None)
        fmt = _format_hms(updated["total_seconds"])
        lbl = updated["label"]
        if had_running:
            return f"Replaced previous timer and started a {fmt} timer for '{lbl}'."
        return f"Started a {fmt} timer for '{lbl}'."

    if act == "pause":
        current = get_timer_state()
        if current["mode"] != "running":
            return f"No timer is currently running (current state: {current['mode']})."
        updated = pause_timer()
        return f"Paused timer '{updated['label']}' with {_format_hms(updated['remaining_seconds'])} remaining."

    if act == "resume":
        updated = resume_timer()
        return f"Resumed timer '{updated['label']}' ({_format_hms(updated['remaining_seconds'])} remaining)."

    if act in {"stop", "reset", "cancel"}:
        updated = reset_timer()
        return f"Stopped and reset timer '{updated['label']}' to {_format_hms(updated['total_seconds'])}."

    if act in {"add", "add_time", "extend"}:
        if total_secs <= 0:
            return "Specify how many minutes or seconds to add to the timer."
        updated = add_timer_seconds(total_secs)
        return (
            f"Added {_format_hms(total_secs)} to timer '{updated['label']}' "
            f"({_format_hms(updated['remaining_seconds'])} remaining)."
        )

    if act in {"open_windows_clock", "windows_clock", "clock_app"}:
        try:
            os.startfile("ms-clock:")
            return "Opened the Windows Clock app."
        except Exception as exc:
            return f"Could not launch Windows Clock: {exc}"

    return f"Unsupported timer action '{action}'. Use start, pause, resume, stop, reset, add_time, or open_windows_clock."


def get_current_time(timezone_name: str = "") -> str:
    """Return the exact current local date, weekday, and clock time (or for a named IANA timezone)."""
    tz_in = (timezone_name or "").strip()
    if tz_in:
        try:
            now = datetime.now(ZoneInfo(tz_in))
        except Exception:
            now = datetime.now().astimezone()
    else:
        now = datetime.now().astimezone()
    tz_label = now.tzname() or "Local"
    return f"It's {now.strftime('%I:%M %p').lstrip('0')} {tz_label} ({now.strftime('%A, %b %d, %Y')})."


def timer_status() -> str:
    """Check the active timer state, remaining time, and focus session totals."""
    st = get_timer_state()
    analytics = get_timer_analytics()
    rem = _format_hms(st["remaining_seconds"])
    tot = _format_hms(st["total_seconds"])
    mode = st["mode"]
    summary = (
        f"Timer '{st['label']}' is {mode}: {rem} remaining (of {tot}). "
        f"Completed sessions: {analytics['completedSessions']} "
        f"({analytics['totalFocusMinutes']} min total, {analytics['streakDays']}d streak)."
    )
    return summary
