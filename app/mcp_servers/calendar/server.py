"""
Standalone Calendar MCP Server for Rufus.
Can be executed via stdio by McpClientManager or any MCP-compliant client.
"""
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.mcp_servers.calendar.tools import (
    calendar_list as _calendar_list,
    calendar_manage as _calendar_manage,
)

mcp = FastMCP("calendar-mcp")


@mcp.tool()
def calendar_manage(
    action: Annotated[
        Literal["create", "update", "delete"],
        Field(description="Calendar operation: create, update, or delete"),
    ],
    title_or_id: Annotated[
        str,
        Field(description="Event title (to create, or partial title/id to locate an existing event)"),
    ],
    new_title: Annotated[
        str,
        Field(description="Replacement title when action='update'"),
    ] = "",
    event_date: Annotated[
        str,
        Field(description="Date: 'YYYY-MM-DD', 'today', or 'tomorrow'"),
    ] = "",
    start_time: Annotated[
        str,
        Field(description="Start time in 'HH:MM' or '3pm' format"),
    ] = "",
    end_time: Annotated[
        str,
        Field(description="Optional end time in 'HH:MM' or '4pm' format"),
    ] = "",
    all_day: Annotated[
        bool,
        Field(description="Set true for an all-day event"),
    ] = False,
    color: Annotated[
        str,
        Field(description="Hex accent color (e.g. '#22d3ee', '#3b82f6', '#10b981')"),
    ] = "#22d3ee",
    target: Annotated[
        Literal["local", "google", "notion"],
        Field(description="Destination store/sync target: local, google, or notion"),
    ] = "local",
) -> str:
    """Creates, updates, or deletes events on Rufus's unified calendar."""
    return _calendar_manage(
        action=action,
        title_or_id=title_or_id,
        new_title=new_title,
        event_date=event_date,
        start_time=start_time,
        end_time=end_time,
        all_day=all_day,
        color=color,
        target=target,
    )


@mcp.tool()
def calendar_list(
    range_mode: Annotated[
        Literal["today", "week", "month", "date"],
        Field(description="Schedule range to inspect: today, week, month, or date"),
    ] = "today",
    date: Annotated[
        str,
        Field(description="Optional specific date ('YYYY-MM-DD', 'today', or 'tomorrow')"),
    ] = "",
) -> str:
    """Reads scheduled calendar events and due tasks for today, this week, this month, or a date."""
    return _calendar_list(range_mode=range_mode, date=date)


if __name__ == "__main__":
    mcp.run()
