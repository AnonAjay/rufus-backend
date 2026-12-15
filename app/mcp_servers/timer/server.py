"""
Standalone Timer MCP Server for Rufus.
Can be executed via stdio by McpClientManager or any MCP-compliant client.
"""
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.mcp_servers.timer.tools import (
    timer_control as _timer_control,
    timer_status as _timer_status,
)

mcp = FastMCP("timer-mcp")


@mcp.tool()
def timer_control(
    action: Annotated[
        Literal["start", "pause", "resume", "stop", "reset", "add_time"],
        Field(description="Timer command: start, pause, resume, stop, reset, or add_time"),
    ],
    duration_minutes: Annotated[
        int,
        Field(description="Duration in whole minutes for 'start' or 'add_time' (e.g. 25)"),
    ] = 0,
    duration_seconds: Annotated[
        int,
        Field(description="Additional duration in seconds (optional, e.g. 30)"),
    ] = 0,
    label: Annotated[
        str,
        Field(description="Optional short task or session name for the timer"),
    ] = "",
) -> str:
    """Controls Rufus's single active focus timer: start, pause, resume, stop, reset, or add time."""
    return _timer_control(
        action=action,
        duration_minutes=duration_minutes,
        duration_seconds=duration_seconds,
        label=label,
    )


@mcp.tool()
def timer_status() -> str:
    """Checks remaining time on the active timer and total completed focus sessions."""
    return _timer_status()


if __name__ == "__main__":
    mcp.run()
