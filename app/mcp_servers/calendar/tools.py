"""
Calendar MCP Tools Implementation for Rufus.
Reads/writes unified SQLite store (data/productivity.db) combining events and date-pinned tasks.
"""
from datetime import datetime, timedelta

from app.productivity.planner_store import (
    create_event,
    delete_event,
    find_event_by_title_or_id,
    list_calendar_range,
    normalize_due_date,
    update_event,
)


def _format_event_time(ev: dict) -> str:
    if ev.get("allDay"):
        return "All day"
    st = ev.get("startTime") or ""
    et = ev.get("endTime") or ""
    if st and et:
        return f"{st}-{et}"
    return st or "Scheduled"


def calendar_manage(
    action: str,
    title: str = "",
    new_title: str = "",
    event_date: str = "",
    start_time: str = "",
    end_time: str = "",
    all_day: bool = False,
    color: str = "#22d3ee",
    target: str = "local",
    title_or_id: str = "",
) -> str:
    """Create, update, or delete a calendar event in Rufus's unified planner."""
    act = (action or "").strip().lower()
    clean_ref = (title or title_or_id or "").strip()

    if act == "create":
        if not clean_ref:
            return "Specify an event title."
        target_date = event_date.strip() or "today"
        try:
            ev = create_event(
                title=clean_ref,
                event_date=target_date,
                start_time=start_time,
                end_time=end_time,
                all_day=all_day,
                color=color,
                origin=target,
            )
        except ValueError as exc:
            return f"Could not create calendar event: {exc}"
        sync_note = f" [queued for {ev['origin']} sync]" if ev["origin"] != "local" else ""
        return f"Scheduled '{ev['title']}' on {ev['eventDate']} ({_format_event_time(ev)}){sync_note}."

    existing = find_event_by_title_or_id(clean_ref)
    if not existing:
        return f"No calendar event found matching '{clean_ref}'."

    if act == "delete":
        delete_event(existing["id"])
        return f"Deleted calendar event '{existing['title']}' ({existing['eventDate']})."

    if act == "update":
        patch: dict = {}
        if new_title.strip():
            patch["title"] = new_title.strip()
        if event_date.strip():
            patch["event_date"] = event_date.strip()
        if start_time.strip():
            patch["start_time"] = start_time.strip()
        if end_time.strip():
            patch["end_time"] = end_time.strip()
        if all_day:
            patch["all_day"] = True
        if color.strip() and color.strip() != "#22d3ee":
            patch["color"] = color.strip()
        if target.strip():
            patch["origin"] = target.strip()
        if not patch:
            return "No fields specified to update."
        try:
            updated = update_event(existing["id"], **patch)
        except ValueError as exc:
            return f"Could not update calendar event: {exc}"
        return f"Updated event '{updated['title']}' on {updated['eventDate']} ({_format_event_time(updated)})."

    return f"Unsupported calendar action '{action}'. Use create, update, or delete."


def calendar_list(range_mode: str = "today", date: str = "") -> str:
    """Inspect calendar events and due tasks for today, this week, this month, or a specific date."""
    today_dt = datetime.now().astimezone().date()
    mode = (range_mode or "today").strip().lower()
    specific = normalize_due_date(date) if date else ""

    if specific:
        start_d = end_d = specific
        label = specific
    elif mode == "week":
        start_d = today_dt.strftime("%Y-%m-%d")
        end_d = (today_dt + timedelta(days=6)).strftime("%Y-%m-%d")
        label = f"{start_d} to {end_d}"
    elif mode == "month":
        start_d = today_dt.replace(day=1).strftime("%Y-%m-%d")
        next_month = (today_dt.replace(day=28) + timedelta(days=4)).replace(day=1)
        end_d = (next_month - timedelta(days=1)).strftime("%Y-%m-%d")
        label = today_dt.strftime("%B %Y")
    else:
        start_d = end_d = today_dt.strftime("%Y-%m-%d")
        label = f"today ({start_d})"

    data = list_calendar_range(start_d, end_d)
    events = data["events"]
    tasks = data["tasks"]
    if not events and not tasks:
        return f"Nothing scheduled on your calendar for {label}."

    lines = [f"Schedule for {label}:"]
    for ev in events[:12]:
        sync_tag = f" ({ev['origin']})" if ev["origin"] != "local" else ""
        lines.append(f"- [Event] {ev['eventDate']} {_format_event_time(ev)}: {ev['title']}{sync_tag}")
    for t in tasks[:12]:
        mark = "[x]" if t["done"] else "[ ]"
        time_part = f" {t['dueTime']}" if t["dueTime"] else ""
        lines.append(f"- [Task {mark}] {t['dueDate']}{time_part}: {t['title']}")
    return "\n".join(lines)
