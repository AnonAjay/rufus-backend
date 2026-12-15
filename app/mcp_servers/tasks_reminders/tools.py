"""
Tasks & Reminders MCP Tools Implementation for Rufus.
Reads/writes unified SQLite store (data/productivity.db) with sync metadata for Google/Notion.
"""
from app.productivity.planner_store import (
    create_task,
    delete_task,
    find_task_by_title_or_id,
    list_tasks,
    update_task,
)


def _format_due(task: dict) -> str:
    d = task.get("dueDate") or ""
    t = task.get("dueTime") or ""
    if d and t:
        return f" (due {d} {t})"
    if d:
        return f" (due {d})"
    return ""


def task_manage(
    action: str,
    title: str = "",
    new_title: str = "",
    due_date: str = "",
    due_time: str = "",
    in_minutes: int = 0,
    priority: str = "normal",
    category: str = "engineering",
    target: str = "local",
    title_or_id: str = "",
) -> str:
    """Create, update, complete, reopen, or delete a task or scheduled reminder."""
    act = (action or "").strip().lower()
    clean_ref = (title or title_or_id or "").strip()

    if act == "create":
        if not clean_ref:
            return "Specify a title for the task or reminder."
        try:
            task = create_task(
                title=clean_ref,
                due_date=due_date,
                due_time=due_time,
                priority=priority,
                category=category,
                origin=target,
                in_minutes=in_minutes,
            )
        except ValueError as exc:
            return f"Could not create task: {exc}"
        sync_note = f" [queued for {task['origin']} sync]" if task["origin"] != "local" else ""
        return f"Created task '{task['title']}'{_format_due(task)} [{task['priority']}]{sync_note}."

    existing = find_task_by_title_or_id(clean_ref)
    if not existing:
        return f"No task found matching '{clean_ref}'."

    if act in {"complete", "done", "finish"}:
        updated = update_task(existing["id"], done=True)
        return f"Marked task '{updated['title']}' as complete."

    if act in {"reopen", "undone", "uncomplete"}:
        updated = update_task(existing["id"], done=False)
        return f"Reopened task '{updated['title']}'."

    if act == "delete":
        delete_task(existing["id"])
        return f"Deleted task '{existing['title']}'."

    if act == "update":
        patch = {}
        if new_title.strip():
            patch["title"] = new_title.strip()
        if due_date.strip():
            patch["due_date"] = due_date.strip()
        if due_time.strip():
            patch["due_time"] = due_time.strip()
        if priority.strip():
            patch["priority"] = priority.strip()
        if category.strip():
            patch["category"] = category.strip()
        if target.strip():
            patch["origin"] = target.strip()
        if not patch:
            return "No fields specified to update."
        try:
            updated = update_task(existing["id"], **patch)
        except ValueError as exc:
            return f"Could not update task: {exc}"
        return f"Updated task '{updated['title']}'{_format_due(updated)}."

    return f"Unsupported task action '{action}'. Use create, update, complete, reopen, or delete."


def task_list(filter_mode: str = "all", date: str = "") -> str:
    """List tasks and scheduled reminders filtered by status or date."""
    res = list_tasks(filter_mode=filter_mode, date_str=date or None)
    items = res["tasks"]
    if not items:
        label = date or filter_mode
        return f"No tasks found for '{label}'."

    lines = []
    for t in items[:15]:
        mark = "[x]" if t["done"] else "[ ]"
        overdue_tag = " [OVERDUE]" if t["overdue"] else ""
        sync_tag = f" ({t['origin']})" if t["origin"] != "local" else ""
        lines.append(f"{mark} {t['title']}{_format_due(t)} [{t['priority']}]{overdue_tag}{sync_tag}")
    return "Tasks & Reminders:\n" + "\n".join(lines)
