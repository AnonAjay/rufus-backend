"""
Standalone Workstation OS MCP Server for Rufus.
Can be executed via stdio by McpClientManager or any MCP-compliant client.
"""
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.mcp_servers.workstation.tools import (
    inspect_screen as _inspect_screen,
    lock_workstation as _lock_workstation,
    open_app as _open_app,
    open_website as _open_website,
    screen_brightness as _screen_brightness,
    system_power as _system_power,
    system_volume as _system_volume,
)

mcp = FastMCP("workstation-mcp")


@mcp.tool()
def open_app(
    app_name: Annotated[
        str,
        Field(
            description=(
                "Name of the application to open, e.g. 'calculator', 'notepad', 'whatsapp', "
                "'vscode', 'chrome', 'spotify', 'antigravity', 'explorer'"
            )
        ),
    ],
) -> str:
    """Opens an approved desktop application on Windows (Calculator, Notepad, WhatsApp, Antigravity, VS Code, Browser/Chrome, Spotify, File Explorer)."""
    return _open_app(app_name)


@mcp.tool()
def open_website(
    url: Annotated[
        str,
        Field(description="The full website URL to open (e.g. 'https://github.com' or 'www.youtube.com')"),
    ],
) -> str:
    """Opens a website URL in the default web browser."""
    return _open_website(url)


@mcp.tool()
def system_volume(
    action: Annotated[
        Literal["get", "set", "up", "down", "mute", "unmute"],
        Field(description="Volume action to perform"),
    ],
    level: Annotated[
        int | None,
        Field(description="Target volume percentage (0 to 100) for set, or step delta for up/down"),
    ] = None,
) -> str:
    """Queries or adjusts the master system volume on Windows (get, set percentage, up, down, mute, unmute)."""
    return _system_volume(action=action, level=level)


@mcp.tool()
def screen_brightness(
    action: Annotated[
        Literal["get", "set", "up", "down"],
        Field(description="Brightness action to perform"),
    ],
    level: Annotated[
        int | None,
        Field(description="Brightness percentage (0 to 100) to set or step delta"),
    ] = None,
    display: Annotated[
        int,
        Field(description="Target display index (1 for primary, 2 for secondary, default 1)"),
    ] = 1,
) -> str:
    """Queries or adjusts the monitor/screen brightness on Windows."""
    return _screen_brightness(action=action, level=level, display=display)


@mcp.tool()
def inspect_screen(
    query: Annotated[
        str,
        Field(
            description=(
                "The specific question to ask about what is visible on screen (e.g. 'what songs are in the list?', "
                "'what error is displayed?'). Leave empty if the user just wants a general screenshot or description."
            )
        ),
    ] = "",
    display: Annotated[
        int,
        Field(description="Target monitor to inspect (1 for primary, 2 for secondary, default 1)"),
    ] = 1,
) -> str:
    """Takes a screenshot of the user's screen and uses vision AI (Moondream) to inspect, read, and understand what is visible. Use whenever the user asks to take a screenshot, look at the screen, read an error, see open songs or apps, or asks any question about what is displayed on their monitor."""
    return _inspect_screen(query=query, display=display)


@mcp.tool()
def lock_workstation(
    confirm: Annotated[
        bool,
        Field(description="Must be set to true to execute workstation lock"),
    ],
) -> str:
    """Locks the Windows workstation screen when the user explicitly requests to lock the PC."""
    return _lock_workstation(confirm=confirm)


@mcp.tool()
def system_power(
    action: Annotated[
        Literal["shutdown", "restart", "sleep", "hibernate"],
        Field(description="Power action to perform on Windows"),
    ],
    confirm: Annotated[
        bool,
        Field(description="Must be set to true to execute system power action"),
    ],
) -> str:
    """Shuts down, restarts, sleeps, or hibernates the Windows PC/laptop when requested."""
    return _system_power(action=action, confirm=confirm)


if __name__ == "__main__":
    mcp.run()
