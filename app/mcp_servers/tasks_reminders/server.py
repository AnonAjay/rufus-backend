"""
Standalone Tasks & Reminders MCP Server for Rufus.
Can be executed via stdio by McpClientManager or any MCP-compliant client.
"""
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.mcp_servers.tasks_reminders.tools import (
    task_list as _task_list,
    task_manage as _task_manage,
)

mcp = FastMCP("tasks-reminders-mcp")


@mcp.tool()
def task_manage(
    action: Annotated[
        Literal["create", "update", "complete", "reopen", "delete"],
        Field(description="Task CRUD operation: create, update, complete, reopen, or delete"),
    ],
    title: Annotated[
        str,
        Field(description="Short descriptive title of the task or reminder (e.g. 'Call Ansh about project report')"),
    ],
    new_title: Annotated[
        str,
        Field(description="Replacement title when action='update'"),
    ] = "",
    due_date: Annotated[
        str,
        Field(description="Due date: 'YYYY-MM-DD', 'today', or 'tomorrow'"),
    ] = "",
    due_time: Annotated[
        str,
        Field(description="Due time in 24h 'HH:MM', '3pm', or relative like 'in 1 minute'"),
    ] = "",
    in_minutes: Annotated[
        int,
        Field(description="Optional relative delay in minutes from now (e.g. 1 for 'in 1 minute')"),
    ] = 0,
    priority: Annotated[
        Literal["normal", "high", "urgent"],
        Field(description="Task priority level"),
    ] = "normal",
    category: Annotated[
        Literal["engineering", "robotics", "daily", "personal"],
        Field(description="Task category"),
    ] = "engineering",
    target: Annotated[
        Literal["local", "google", "notion"],
        Field(description="Destination store/sync target: local, google, or notion"),
    ] = "local",
) -> str:
    """Creates, updates, completes, reopens, or deletes tasks and scheduled reminders."""
    return _task_manage(
        action=action,
        title=title,
        new_title=new_title,
        due_date=due_date,
        due_time=due_time,
        in_minutes=in_minutes,
        priority=priority,
        category=category,
        target=target,
    )


@mcp.tool()
def task_list(
    filter_mode: Annotated[
        Literal["all", "today", "scheduled", "upcoming", "overdue", "completed"],
        Field(description="Filter tasks: all, today, scheduled, upcoming, overdue, or completed"),
    ] = "all",
    date: Annotated[
        str,
        Field(description="Optional specific date filter ('YYYY-MM-DD', 'today', or 'tomorrow')"),
    ] = "",
) -> str:
    """Lists Rufus tasks and reminders by filter or date."""
    return _task_list(filter_mode=filter_mode, date=date)


if __name__ == "__main__":
    mcp.run()
