"""
MCP Host / Client Manager for Rufus Backend.
Maintains persistent async ClientSession connections over stdio to registered
FastMCP servers (starting with WhatsApp, extensible to Calendar, Calls, Email, etc.).
"""
import asyncio
import logging
import os
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

logger = logging.getLogger(__name__)

BACKEND_DIR = Path(__file__).resolve().parent.parent.parent


@dataclass(frozen=True)
class McpServerConfig:
    name: str
    module: str
    cwd: Path = BACKEND_DIR
    enabled: bool = True
    namespace_prefix: bool = True
    call_timeout_seconds: float = 25.0


DEFAULT_MCP_SERVERS: list[McpServerConfig] = [
    McpServerConfig(
        name="whatsapp",
        module="app.mcp_servers.whatsapp.server",
        cwd=BACKEND_DIR,
        enabled=True,
        namespace_prefix=True,
        call_timeout_seconds=25.0,
    ),
    McpServerConfig(
        name="workstation",
        module="app.mcp_servers.workstation.server",
        cwd=BACKEND_DIR,
        enabled=True,
        namespace_prefix=False,
        call_timeout_seconds=65.0,
    ),
    McpServerConfig(
        name="spotify",
        module="app.mcp_servers.spotify.server",
        cwd=BACKEND_DIR,
        enabled=True,
        namespace_prefix=False,
        call_timeout_seconds=25.0,
    ),
    McpServerConfig(
        name="timer",
        module="app.mcp_servers.timer.server",
        cwd=BACKEND_DIR,
        enabled=True,
        namespace_prefix=False,
        call_timeout_seconds=15.0,
    ),
    McpServerConfig(
        name="tasks_reminders",
        module="app.mcp_servers.tasks_reminders.server",
        cwd=BACKEND_DIR,
        enabled=True,
        namespace_prefix=False,
        call_timeout_seconds=15.0,
    ),
    McpServerConfig(
        name="calendar",
        module="app.mcp_servers.calendar.server",
        cwd=BACKEND_DIR,
        enabled=True,
        namespace_prefix=False,
        call_timeout_seconds=15.0,
    ),
    McpServerConfig(
        name="weather",
        module="app.mcp_servers.weather.server",
        cwd=BACKEND_DIR,
        enabled=True,
        namespace_prefix=False,
        call_timeout_seconds=15.0,
    ),
]


class McpClientManager:
    """Manages persistent MCP ClientSessions and dynamic tool discovery."""

    def __init__(self, servers: Optional[list[McpServerConfig]] = None) -> None:
        self._configs: dict[str, McpServerConfig] = {
            cfg.name: cfg for cfg in (servers if servers is not None else DEFAULT_MCP_SERVERS)
        }
        self._sessions: dict[str, ClientSession] = {}
        self._stacks: dict[str, AsyncExitStack] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._tool_routes: dict[str, tuple[str, str]] = {}
        self._discovered_schemas: dict[str, dict[str, Any]] = {}

    def _get_lock(self, server_name: str) -> asyncio.Lock:
        if server_name not in self._locks:
            self._locks[server_name] = asyncio.Lock()
        return self._locks[server_name]

    def register_server(self, config: McpServerConfig) -> None:
        """Register or replace an MCP server configuration."""
        self._configs[config.name] = config

    async def connect_server(self, server_name: str) -> bool:
        """Connect to a single MCP server over stdio and cache its discovered tools."""
        cfg = self._configs.get(server_name)
        if cfg is None or not cfg.enabled:
            return False

        async with self._get_lock(server_name):
            if server_name in self._sessions:
                return True

            stack = AsyncExitStack()
            try:
                env = os.environ.copy()
                existing_pp = env.get("PYTHONPATH", "")
                cwd_str = str(cfg.cwd)
                env["PYTHONPATH"] = f"{cwd_str}{os.pathsep}{existing_pp}" if existing_pp else cwd_str

                params = StdioServerParameters(
                    command=sys.executable,
                    args=["-m", cfg.module],
                    cwd=cwd_str,
                    env=env,
                )
                read_stream, write_stream = await stack.enter_async_context(stdio_client(params))
                session = await stack.enter_async_context(ClientSession(read_stream, write_stream))
                await asyncio.wait_for(session.initialize(), timeout=15.0)

                tools_resp = await asyncio.wait_for(session.list_tools(), timeout=10.0)
                discovered = getattr(tools_resp, "tools", []) or []

                self._stacks[server_name] = stack
                self._sessions[server_name] = session

                for tool in discovered:
                    raw_name = tool.name
                    if not cfg.namespace_prefix or raw_name.startswith(f"{server_name}_"):
                        namespaced = raw_name
                    else:
                        namespaced = f"{server_name}_{raw_name}"
                    self._tool_routes[namespaced] = (server_name, raw_name)
                    self._discovered_schemas[namespaced] = {
                        "name": namespaced,
                        "description": tool.description or f"MCP tool {namespaced}",
                        "parameters": tool.inputSchema or {"type": "object", "properties": {}},
                    }

                logger.info(
                    "Connected MCP server '%s' with %d tools: %s",
                    server_name,
                    len(discovered),
                    [t.name for t in discovered],
                )
                return True
            except Exception as exc:
                logger.warning("Failed to connect MCP server '%s': %s", server_name, exc)
                try:
                    await stack.aclose()
                except Exception:
                    pass
                return False

    async def connect_all(self) -> dict[str, bool]:
        """Connect all enabled MCP servers."""
        results: dict[str, bool] = {}
        for name, cfg in self._configs.items():
            if cfg.enabled:
                results[name] = await self.connect_server(name)
        return results

    async def close_server(self, server_name: str) -> None:
        """Close a single MCP server session and remove its tool routes."""
        self._sessions.pop(server_name, None)
        for tool_key in [k for k, (srv, _) in self._tool_routes.items() if srv == server_name]:
            self._tool_routes.pop(tool_key, None)
            self._discovered_schemas.pop(tool_key, None)

        stack = self._stacks.pop(server_name, None)
        if stack is not None:
            try:
                await stack.aclose()
            except RuntimeError as exc:
                logger.debug("MCP exit stack cleanup note for '%s': %s", server_name, exc)
            except Exception as exc:
                logger.warning("Error closing MCP server '%s': %s", server_name, exc)

    async def close_all(self) -> None:
        """Disconnect all MCP servers."""
        for name in list(self._stacks.keys()):
            await self.close_server(name)

    def has_tool(self, namespaced_name: str) -> bool:
        route = self._tool_routes.get(namespaced_name)
        if not route:
            return False
        server_name, _ = route
        return server_name in self._sessions

    def get_discovered_definitions(self) -> list[dict[str, Any]]:
        """Return tool definitions discovered from live MCP servers."""
        return [dict(schema) for schema in self._discovered_schemas.values()]

    async def call_tool(self, namespaced_name: str, arguments: dict[str, Any]) -> str:
        """Invoke a namespaced tool over its active MCP ClientSession."""
        route = self._tool_routes.get(namespaced_name)
        if not route:
            raise RuntimeError(f"Tool '{namespaced_name}' is not routed to any connected MCP server")

        server_name, raw_name = route
        session = self._sessions.get(server_name)
        if session is None:
            reconnected = await self.connect_server(server_name)
            if not reconnected:
                raise RuntimeError(f"MCP server '{server_name}' is unavailable")
            session = self._sessions[server_name]

        cfg = self._configs.get(server_name)
        timeout = cfg.call_timeout_seconds if cfg is not None else 25.0
        result = await asyncio.wait_for(
            session.call_tool(raw_name, arguments or {}),
            timeout=timeout,
        )
        text_parts = [
            item.text
            for item in (getattr(result, "content", None) or [])
            if getattr(item, "text", None) is not None
        ]
        output = "\n".join(text_parts).strip()
        if getattr(result, "isError", False):
            return output or f"MCP tool '{namespaced_name}' returned an error."
        return output

    def get_status(self) -> dict[str, Any]:
        """Return status of configured and connected MCP servers."""
        return {
            "servers": {
                name: {
                    "module": cfg.module,
                    "enabled": cfg.enabled,
                    "connected": name in self._sessions,
                }
                for name, cfg in self._configs.items()
            },
            "tools": sorted(self._tool_routes.keys()),
        }


def extract_fastmcp_tools(
    server_name: str,
    mcp_instance: Any,
    namespace_prefix: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Callable[..., Any]]]:
    """
    Extract LLM-ready tool schemas and callables directly from a FastMCP server instance.
    Ensures @mcp.tool() definitions remain the single source of truth across live MCP and
    offline/benchmark fallback paths.
    """
    schemas: list[dict[str, Any]] = []
    registry: dict[str, Callable[..., Any]] = {}

    tool_manager = getattr(mcp_instance, "_tool_manager", None)
    raw_tools = tool_manager.list_tools() if tool_manager is not None else []
    for tool in raw_tools:
        raw_name = tool.name
        if not namespace_prefix or raw_name.startswith(f"{server_name}_"):
            namespaced = raw_name
        else:
            namespaced = f"{server_name}_{raw_name}"
        schemas.append({
            "name": namespaced,
            "description": tool.description or f"MCP tool {namespaced}",
            "parameters": tool.parameters or {"type": "object", "properties": {}},
        })
        fn = getattr(tool, "fn", None)
        if callable(fn):
            registry[namespaced] = fn

    return schemas, registry


mcp_manager = McpClientManager()
