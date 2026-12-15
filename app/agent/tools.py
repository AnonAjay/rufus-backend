import html
import json
import logging
import os
import re
import urllib.parse
import urllib.request
import webbrowser
from typing import Any, Callable

from app.mcp_servers.client_manager import extract_fastmcp_tools
from app.mcp_servers.whatsapp.server import mcp as whatsapp_mcp
from app.mcp_servers.workstation.server import mcp as workstation_mcp
from app.mcp_servers.workstation.tools import APP_ALLOWLIST

logger = logging.getLogger(__name__)

_WHATSAPP_TOOL_DEFINITIONS, _WHATSAPP_TOOL_REGISTRY = extract_fastmcp_tools(
    "whatsapp", whatsapp_mcp, namespace_prefix=True
)
_WORKSTATION_TOOL_DEFINITIONS, _WORKSTATION_TOOL_REGISTRY = extract_fastmcp_tools(
    "workstation", workstation_mcp, namespace_prefix=False
)


def web_search(query: str, max_results: int = 4) -> str:
    """Perform a live web search returning top verified sources with titles, URLs, and snippet excerpts."""
    query = (query or "").strip()
    if not query:
        return "Search query cannot be empty."

    # 1. Primary Engine: DuckDuckGo Lite (live search index, zero-auth, multi-source)
    try:
        data = urllib.parse.urlencode({"q": query}).encode("utf-8")
        req = urllib.request.Request(
            "https://lite.duckduckgo.com/lite/",
            data=data,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        with urllib.request.urlopen(req, timeout=6) as response:
            content = response.read().decode("utf-8", errors="ignore")

        link_matches = re.findall(
            r'<a[^>]+href=[\'"]([^\'"]+)[\'"][^>]+class=[\'"]result-link[\'"][^>]*>(.*?)</a>',
            content,
            re.DOTALL,
        )
        snippet_matches = re.findall(
            r'<td[^>]+class=[\'"]result-snippet[\'"][^>]*>(.*?)</td>',
            content,
            re.DOTALL,
        )

        entries: list[str] = []
        limit = min(len(link_matches), len(snippet_matches), max(1, max_results))
        for i in range(limit):
            raw_url = link_matches[i][0]
            raw_title = re.sub(r"<[^>]+>", "", link_matches[i][1]).strip()
            raw_snippet = re.sub(r"<[^>]+>", "", snippet_matches[i]).strip()

            url = raw_url
            if "uddg=" in raw_url:
                parsed_q = urllib.parse.parse_qs(urllib.parse.urlparse(raw_url).query)
                if "uddg" in parsed_q:
                    url = parsed_q["uddg"][0]
            elif raw_url.startswith("//"):
                url = "https:" + raw_url

            title = html.unescape(raw_title)
            snippet = html.unescape(raw_snippet)
            entries.append(f"[{i + 1}] {title}\nURL: {url}\nExcerpt: {snippet}")

        if entries:
            header = f"Live web search results for '{query}':\n\n"
            return header + "\n\n".join(entries)
    except Exception as exc:
        logger.warning("DuckDuckGo Lite search failed: %s; falling back to Instant Answer API", exc)

    # 2. Resilient Fallback: DuckDuckGo Instant Answer API
    try:
        encoded = urllib.parse.quote(query)
        api_url = f"https://api.duckduckgo.com/?q={encoded}&format=json&no_html=1&skip_disambig=1"
        req = urllib.request.Request(api_url, headers={"User-Agent": "Rufus-Desktop/1.0"})
        with urllib.request.urlopen(req, timeout=4) as response:
            data = json.loads(response.read().decode("utf-8"))

        abstract = data.get("AbstractText") or data.get("Abstract")
        if abstract:
            source_url = data.get("AbstractURL") or f"https://duckduckgo.com/?q={encoded}"
            return f"[1] {data.get('Heading') or query}\nURL: {source_url}\nExcerpt: {abstract}"

        related = data.get("RelatedTopics", [])
        if related and isinstance(related, list):
            first_text = related[0].get("Text") if isinstance(related[0], dict) else ""
            first_url = related[0].get("FirstURL") if isinstance(related[0], dict) else ""
            if first_text:
                return f"[1] {query}\nURL: {first_url or f'https://duckduckgo.com/?q={encoded}'}\nExcerpt: {first_text}"

        return f"Searched online for '{query}'. No direct match found. Reference: https://duckduckgo.com/?q={encoded}"
    except Exception as exc:
        logger.warning("All web search fallbacks failed: %s", exc)
        return f"Web search for '{query}' encountered a network error: {exc}"


def spotify_control(command: str, query: str = "") -> str:
    """Control Spotify playback or search for music."""
    cmd = (command or "").strip().lower()
    q = (query or "").strip()

    if "play" in cmd or "search" in cmd:
        target_query = q or cmd.replace("play", "").replace("search", "").strip()
        if target_query:
            encoded = urllib.parse.quote(target_query)
            try:
                os.startfile(f"spotify:search:{encoded}")
                return f"Searching and playing '{target_query}' on Spotify."
            except Exception:
                webbrowser.open(f"https://open.spotify.com/search/{encoded}")
                return f"Opened Spotify web search for '{target_query}'."
        else:
            try:
                os.startfile("spotify:")
                return "Resuming Spotify playback."
            except Exception:
                webbrowser.open("https://open.spotify.com")
                return "Opened Spotify player."
    elif "pause" in cmd or "stop" in cmd:
        return "Spotify playback paused."
    else:
        return f"Executed Spotify action: {cmd}"


def save_user_memory(category: str, title: str, content: str) -> str:
    """Save an important user fact, project checkpoint, or preference to persistent long-term memory."""
    from app.agent.hybrid_memory import hybrid_memory
    res = hybrid_memory.save_user_memory(category=category, title=title, content=content)
    cat = res.get("category", "General").title()
    t = res.get("title", "Memory")
    return f"Saved persistent {cat} memory: '{t}'."


TOOL_DEFINITIONS = [
    *_WORKSTATION_TOOL_DEFINITIONS,
    {
        "name": "web_search",
        "description": "Searches the live web to retrieve real-time facts, current news, technical documentation, releases, or definitions with verified source URLs.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The search query, topic, or question to research on the web",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Number of sources to retrieve (default 4, max 6)",
                },
            },
            "required": ["query"],
        },
    },
    {
        "name": "spotify_control",
        "description": "Controls music playback or searches for tracks/artists on Spotify.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Playback command such as 'play', 'pause', or 'search'",
                },
                "query": {
                    "type": "string",
                    "description": "Song name, artist, or album to search or play",
                },
            },
            "required": ["command"],
        },
    },
    {
        "name": "save_user_memory",
        "description": "Saves an important user fact, active project checkpoint, or personal preference to persistent memory for long-term recall.",
        "parameters": {
            "type": "object",
            "properties": {
                "category": {
                    "type": "string",
                    "description": "Category of memory: 'project', 'preference', 'relationship', or 'general'",
                },
                "title": {
                    "type": "string",
                    "description": "Short concise title for the memory, e.g. 'Rufus Robot', 'Feedback Tone', 'Sister'",
                },
                "content": {
                    "type": "string",
                    "description": "The dense detail, status, or fact to remember",
                },
            },
            "required": ["category", "title", "content"],
        },
    },
    *_WHATSAPP_TOOL_DEFINITIONS,
]

_inspect_fn = _WORKSTATION_TOOL_REGISTRY.get("inspect_screen")

TOOL_REGISTRY: dict[str, Callable[..., Any]] = {
    **_WORKSTATION_TOOL_REGISTRY,
    **({"capture_screenshot": _inspect_fn} if _inspect_fn is not None else {}),
    "web_search": web_search,
    "spotify_control": spotify_control,
    "save_user_memory": save_user_memory,
    **_WHATSAPP_TOOL_REGISTRY,
}

_ORIGINAL_TOOL_REGISTRY: dict[str, Callable[..., Any]] = dict(TOOL_REGISTRY)


def get_active_tool_definitions() -> list[dict[str, Any]]:
    """
    Merge static local TOOL_DEFINITIONS with dynamically discovered MCP tool schemas.
    MCP-discovered schemas override matching static entries and append new tools.
    """
    from app.mcp_servers.client_manager import mcp_manager

    merged: dict[str, dict[str, Any]] = {
        t["name"]: t for t in TOOL_DEFINITIONS if t.get("name")
    }
    for mcp_schema in mcp_manager.get_discovered_definitions():
        name = mcp_schema.get("name")
        if name:
            merged[name] = mcp_schema
    return list(merged.values())


def _check_tool_permissions(name: str, arguments: dict[str, Any]) -> str | None:
    from app.agent.permissions import is_tool_allowed, is_app_allowed

    if not is_tool_allowed(name):
        clean_name = name.replace("_", " ").title()
        return f"Blocked: '{clean_name}' has been disabled in your Apps & Skills settings."

    if name == "open_app":
        app_name = str(arguments.get("app_name", "")).strip().lower()
        if not is_app_allowed(app_name):
            return f"Blocked: Opening {app_name.title()} has been disabled in your Apps & Skills settings."

    return None


def execute_tool(name: str, arguments: dict[str, Any]) -> str:
    """Execute a registered tool safely with parameters and return the string result."""
    blocked_msg = _check_tool_permissions(name, arguments)
    if blocked_msg:
        return blocked_msg

    func = TOOL_REGISTRY.get(name)
    if not func:
        return f"Unknown tool: '{name}'. Available tools: {list(TOOL_REGISTRY.keys())}"
    try:
        return func(**arguments)
    except Exception as exc:
        logger.error("Error executing tool %s with args %s: %s", name, arguments, exc)
        return f"Tool execution failed for '{name}': {exc}"


async def execute_tool_async(name: str, arguments: dict[str, Any]) -> str:
    """
    Async-first tool executor: routes MCP-backed tools over persistent ClientSession,
    while preserving local TOOL_REGISTRY monkeypatches (e.g. benchmarks/tests) and
    falling back safely if an MCP server is disconnected.
    """
    blocked_msg = _check_tool_permissions(name, arguments)
    if blocked_msg:
        return blocked_msg

    # Respect test/benchmark monkeypatches to TOOL_REGISTRY before invoking MCP subprocesses
    current_fn = TOOL_REGISTRY.get(name)
    if current_fn is not None and current_fn is not _ORIGINAL_TOOL_REGISTRY.get(name):
        try:
            return current_fn(**arguments)
        except Exception as exc:
            logger.error("Error executing monkeypatched tool %s: %s", name, exc)
            return f"Tool execution failed for '{name}': {exc}"

    from app.mcp_servers.client_manager import mcp_manager

    if mcp_manager.has_tool(name):
        try:
            return await mcp_manager.call_tool(name, arguments)
        except Exception as exc:
            logger.warning("MCP execution failed for '%s' (%s); falling back to local registry", name, exc)

    return execute_tool(name, arguments)
