"""
Standalone Weather MCP Server for Rufus.
Can be executed via stdio by McpClientManager or any MCP-compliant client.
"""
from typing import Annotated

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.mcp_servers.weather.tools import get_weather as _get_weather

mcp = FastMCP("weather-mcp")


@mcp.tool()
def get_weather(
    location: Annotated[
        str,
        Field(description="City or place name (e.g. 'Mumbai', 'London'). Leave empty for current IP city."),
    ] = "",
    days: Annotated[
        int,
        Field(description="Number of forecast days (1 for today, up to 5)."),
    ] = 1,
) -> str:
    """Fetches real-time weather conditions and forecast using the Open-Meteo API."""
    return _get_weather(location=location, days=days)


if __name__ == "__main__":
    mcp.run()
