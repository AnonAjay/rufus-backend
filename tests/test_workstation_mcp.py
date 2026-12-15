import asyncio
from app.agent import tools as agent_tools
from app.mcp_servers.client_manager import BACKEND_DIR, McpClientManager, McpServerConfig
import app.mcp_servers.client_manager as cm_mod


def test_real_mcp_client_session_stdio_workstation_server(monkeypatch):
    async def _run_workstation_roundtrip():
        mgr = McpClientManager(
            servers=[
                McpServerConfig(
                    name="workstation",
                    module="app.mcp_servers.workstation.server",
                    cwd=BACKEND_DIR,
                    enabled=True,
                    namespace_prefix=False,
                    call_timeout_seconds=65.0,
                )
            ]
        )
        monkeypatch.setattr(cm_mod, "mcp_manager", mgr)
        try:
            statuses = await mgr.connect_all()
            assert statuses == {"workstation": True}

            status_info = mgr.get_status()
            assert status_info["servers"]["workstation"]["connected"] is True
            expected = {
                "open_app",
                "open_website",
                "system_volume",
                "screen_brightness",
                "inspect_screen",
                "lock_workstation",
                "system_power",
            }
            assert expected.issubset(set(status_info["tools"]))
            # Must NOT get prefixed with workstation_
            assert not any(t.startswith("workstation_") for t in status_info["tools"])

            static_ws = {t["name"]: t for t in agent_tools.TOOL_DEFINITIONS if t["name"] in expected}
            live_ws = {t["name"]: t for t in mgr.get_discovered_definitions() if t["name"] in expected}
            assert static_ws == live_ws

            # Test live stdio RPC roundtrip for safe unconfirmed lock_workstation & system_power calls
            res = await agent_tools.execute_tool_async("lock_workstation", {"confirm": False})
            assert "Confirmation parameter required" in res

            pwr_res = await agent_tools.execute_tool_async("system_power", {"action": "shutdown", "confirm": False})
            assert "Confirmation parameter required" in pwr_res

            # Benchmark contract: monkeypatched TOOL_REGISTRY overrides stdio MCP
            monkeypatch.setitem(
                agent_tools.TOOL_REGISTRY,
                "system_volume",
                lambda action, level=None: f"STUB_VOL:{action}:{level}",
            )
            stub_res = await agent_tools.execute_tool_async("system_volume", {"action": "set", "level": 50})
            assert stub_res == "STUB_VOL:set:50"
        finally:
            await mgr.close_all()

    asyncio.run(_run_workstation_roundtrip())
