import asyncio
import base64
import logging
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi import File, Form, UploadFile
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from app.agent.graph import run_agent
from app.agent.llm_router import LLMServiceUnavailableError
from app.agent.memory import conversation_memory
from app.agent.stt_client import transcribe_audio
from app.agent.tts_client import get_tts_audio_mime_type, synthesize_speech, use_tts_session
from app.config import get_settings


router = APIRouter(prefix="/agent", tags=["agent"])
logger = logging.getLogger(__name__)
CLARIFICATION_REPLY = "Sorry, I didn't catch that. Can you say that again?"


class ChatRequest(BaseModel):
    session_id: str = Field(..., min_length=1)
    message: str = Field(..., min_length=1)
    persona: str = Field(default="companion")
    model_id: str | None = None
    provider: str | None = None
    client_mode: str = Field(default="desktop")


class ChatResponse(BaseModel):
    reply: str
    model_used: str
    action_type: str = "speech"
    confidence: float = 0.95
    actions: list[str] = Field(default_factory=list)
    authorization: dict[str, Any] | None = None


class VoiceResponse(BaseModel):
    transcript: str
    reply_text: str
    model_used: str
    audio_base64: str
    audio_mime_type: str
    action_type: str = "speech"
    confidence: float = 0.95
    actions: list[str] = Field(default_factory=list)
    authorization: dict[str, Any] | None = None


class ApprovalDecisionRequest(BaseModel):
    session_id: str = Field(..., min_length=1)
    decision: str = Field(..., pattern="^(approved|denied)$")
    edited_text: str | None = None
    persona: str = Field(default="companion")
    model_id: str | None = None
    provider: str | None = None


@router.post("/chat", response_model=ChatResponse)
async def chat(request: ChatRequest) -> ChatResponse:
    try:
        result = await run_agent(
            request.session_id,
            request.message,
            persona=request.persona,
            model_id=request.model_id,
            provider=request.provider,
            client_mode=request.client_mode,
        )
    except LLMServiceUnavailableError as exc:
        detail = str(exc) if get_settings().debug else "Configured LLM provider unavailable"
        raise HTTPException(status_code=503, detail=detail) from exc

    from app.agent.graph import sanitize_reply
    from app.devices.robot_router import dispatch_robot_tts_if_enabled, resolve_tts_routing_target

    cleaned_reply = sanitize_reply(result.get("reply", "")) or "I've handled that for you."
    if resolve_tts_routing_target() == "robot":
        asyncio.create_task(dispatch_robot_tts_if_enabled(cleaned_reply))

    return ChatResponse(
        reply=cleaned_reply,
        model_used=result.get("model_used") or get_settings().ollama_model,
        action_type=result.get("action_type", "speech"),
        confidence=float(result.get("confidence", 0.95)),
        actions=result.get("actions", []),
        authorization=result.get("authorization"),
    )


@router.post("/voice", response_model=VoiceResponse)
async def voice(
    session_id: str = Form(..., min_length=1),
    audio_file: UploadFile = File(...),
    persona: str = Form("companion"),
    model_id: str | None = Form(None),
    provider: str | None = Form(None),
    client_mode: str = Form("desktop"),
) -> VoiceResponse:
    audio_bytes = await audio_file.read()
    mime_type = audio_file.content_type or "application/octet-stream"
    settings = get_settings()

    try:
        transcript = (await transcribe_audio(audio_bytes, mime_type)).strip()
    except Exception as exc:
        logger.warning("STT failed for voice request: %s", exc)
        transcript = ""

    actions: list[str] = []
    action_type = "speech"
    confidence = 0.95
    authorization: dict[str, Any] | None = None
    if transcript:
        try:
            result = await run_agent(
                session_id,
                transcript,
                persona=persona,
                model_id=model_id,
                provider=provider,
                client_mode=client_mode,
            )
            reply_text = result["reply"]
            model_used = result.get("model_used") or settings.ollama_model
            actions = result.get("actions", [])
            action_type = result.get("action_type", "speech")
            confidence = float(result.get("confidence", 0.95))
            authorization = result.get("authorization")
        except LLMServiceUnavailableError as exc:
            detail = str(exc) if settings.debug else "Configured Ollama model unavailable"
            raise HTTPException(status_code=503, detail=detail) from exc
    else:
        reply_text = CLARIFICATION_REPLY
        model_used = settings.ollama_model

    from app.devices.robot_router import dispatch_robot_tts_if_enabled, resolve_tts_routing_target
    from app.settings.settings_store import get_desktop_tts_muted, get_island_settings

    tts_target = resolve_tts_routing_target()
    is_laptop_muted = (
        bool(get_island_settings().get("islandTtsMuted"))
        if client_mode == "island"
        else get_desktop_tts_muted()
    )

    audio_base64 = ""
    audio_mime_type = ""
    if tts_target == "robot":
        asyncio.create_task(dispatch_robot_tts_if_enabled(reply_text))
    elif tts_target == "laptop" and not is_laptop_muted:
        try:
            with use_tts_session(session_id):
                speech_bytes = await synthesize_speech(reply_text)
            audio_base64 = base64.b64encode(speech_bytes).decode("ascii")
            audio_mime_type = get_tts_audio_mime_type()
        except Exception as exc:
            logger.warning("TTS failed for voice request: %s", exc)

    return VoiceResponse(
        transcript=transcript,
        reply_text=reply_text,
        model_used=model_used,
        audio_base64=audio_base64,
        audio_mime_type=audio_mime_type,
        action_type=action_type,
        confidence=confidence,
        actions=actions,
        authorization=authorization,
    )


@router.post("/approvals/decide", response_model=ChatResponse)
async def decide_pending_approval(request: ApprovalDecisionRequest) -> ChatResponse:
    """Resolve an active HITL approval card directly from UI Approve/Deny/Edit actions."""
    from app.agent.graph import resolve_pending_approval, sanitize_reply

    result = await resolve_pending_approval(
        session_id=request.session_id,
        decision=request.decision,
        edited_text=request.edited_text,
        persona=request.persona,
        model_id=request.model_id,
        provider=request.provider,
    )
    cleaned_reply = sanitize_reply(result.get("reply", "")) or "Done."
    return ChatResponse(
        reply=cleaned_reply,
        model_used=result.get("model_used") or "pending_action_gate",
        action_type=result.get("action_type", "action"),
        confidence=float(result.get("confidence", 1.0)),
        actions=result.get("actions", []),
        authorization=None,
    )


@router.get("/history/{session_id}")
async def history(session_id: str) -> dict[str, list[dict[str, str]]]:
    return {"messages": conversation_memory.get_history(session_id)}


# --- 3-Tier Hybrid Memory & Session Endpoints ---

class CreateSessionRequest(BaseModel):
    title: str = Field(default="New Conversation")


@router.get("/sessions")
async def list_sessions(limit: int = 50):
    """Retrieve previous conversations for the History tab."""
    from app.agent.hybrid_memory import hybrid_memory
    sessions = hybrid_memory.list_sessions(limit=limit)
    return {"sessions": sessions}


@router.post("/sessions")
async def create_session(request: CreateSessionRequest | None = None):
    """Initialize a fresh conversation session."""
    import uuid
    from app.agent.hybrid_memory import hybrid_memory
    new_id = str(uuid.uuid4())
    title = request.title if request and request.title else "New Conversation"
    session_data = hybrid_memory.ensure_session(new_id, title=title)
    return session_data


@router.get("/sessions/{session_id}/messages")
async def get_session_messages(session_id: str):
    """Retrieve all turns for a specific session and restore any still-active HITL authorization card."""
    from app.agent.graph import build_authorization_payload
    from app.agent.hybrid_memory import hybrid_memory

    messages = hybrid_memory.get_session_messages(session_id)
    pending = hybrid_memory.get_pending_action(session_id)
    if pending and pending.get("stage") == "awaiting_confirmation" and messages:
        for msg in reversed(messages):
            if msg.get("sender") == "assistant":
                msg["authorization"] = build_authorization_payload(
                    session_id=session_id,
                    tool_name=pending["tool_name"],
                    arguments=pending["arguments"],
                    candidates=pending.get("candidates"),
                    expires_in_seconds=pending.get("remaining_seconds", 300),
                )
                break
    return {"session_id": session_id, "messages": messages}


class SessionModelRequest(BaseModel):
    provider: str = Field(default="")
    model_id: str = Field(default="")


@router.patch("/sessions/{session_id}/model")
async def set_session_model(session_id: str, req: SessionModelRequest):
    """Persist a conversation-specific LLM model override (or empty strings for global default)."""
    from app.agent.hybrid_memory import hybrid_memory
    return hybrid_memory.set_session_model(session_id, provider=req.provider, model_id=req.model_id)


@router.delete("/sessions/{session_id}")
async def delete_session(session_id: str):
    """Delete a session and associated message archive."""
    from app.agent.hybrid_memory import hybrid_memory
    success = hybrid_memory.delete_session(session_id)
    return {"success": success, "session_id": session_id}


@router.get("/memory/search")
async def search_memory(q: str = ""):
    """FTS5 keyword search across all stored conversations."""
    from app.agent.hybrid_memory import hybrid_memory
    results = hybrid_memory.search_keyword(q)
    return {"query": q, "results": results}


# --- Persistent Semantic User & Project Memory Endpoints ---

class SaveMemoryRequest(BaseModel):
    category: str = Field(default="project")
    title: str = Field(..., min_length=1)
    content: str = Field(..., min_length=1)
    memory_id: str | None = None


@router.get("/memories")
async def list_user_memories(category: str | None = None):
    """Retrieve all persistent user and project memories."""
    from app.agent.hybrid_memory import hybrid_memory
    memories = hybrid_memory.get_all_user_memories(category=category)
    return {"total": len(memories), "memories": memories}


@router.post("/memories")
async def save_user_memory_endpoint(req: SaveMemoryRequest):
    """Create or update a persistent user or project memory."""
    from app.agent.hybrid_memory import hybrid_memory
    item = hybrid_memory.save_user_memory(
        category=req.category,
        title=req.title,
        content=req.content,
        memory_id=req.memory_id,
    )
    return {"success": True, "memory": item}


@router.delete("/memories/{memory_id}")
async def delete_user_memory_endpoint(memory_id: str):
    """Delete a persistent user memory item."""
    from app.agent.hybrid_memory import hybrid_memory
    success = hybrid_memory.delete_user_memory(memory_id)
    return {"success": success, "memory_id": memory_id}


# --- Application Discovery & MCP Endpoints ---

@router.get("/apps")
async def list_discovered_apps():
    """Return all cached applications with their installation status on Windows."""
    from app.agent.discovery import get_installed_apps
    apps = get_installed_apps()
    return {"total": len(apps), "applications": apps}


@router.post("/apps/scan")
async def trigger_apps_scan():
    """Trigger a live Windows Registry, Start Menu, and PATH scan to refresh discovered apps."""
    from app.agent.discovery import scan_system_applications
    apps = scan_system_applications()
    return {"total": len(apps), "scanned_at": "now", "applications": apps}


# --- Dynamic Apps & Skills Permissions Endpoints ---

class UpdatePermissionsRequest(BaseModel):
    apps: dict[str, bool] | None = None
    skills: dict[str, bool] | None = None
    integrations: list[dict[str, Any]] | None = None


@router.get("/apps/permissions")
async def get_app_permissions():
    """Retrieve active app and tool allowlist/denylist."""
    from app.agent.permissions import get_permissions
    return get_permissions()


@router.post("/apps/permissions")
async def update_app_permissions(req: UpdatePermissionsRequest):
    """Update active permissions when user toggles apps or skills in the UI."""
    from app.agent.permissions import update_permissions
    payload = {}
    if req.apps is not None:
        payload["apps"] = req.apps
    if req.skills is not None:
        payload["skills"] = req.skills
    if req.integrations is not None:
        payload["integrations"] = req.integrations
    updated = update_permissions(payload)
    return {"success": True, "permissions": updated}


@router.get("/mcp/status")
async def get_mcp_status():
    """Return connected MCP servers and dynamically discovered namespaced tools."""
    from app.mcp_servers.client_manager import mcp_manager
    return mcp_manager.get_status()


@router.post("/whatsapp/contacts/import-vcf")
async def import_whatsapp_contacts_vcf(file: UploadFile = File(...)):
    """Bulk import contacts from an uploaded vCard (.vcf) file into WhatsApp SQLite storage."""
    from app.mcp_servers.whatsapp.contacts import import_contacts_vcf

    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Uploaded .vcf file is empty.")

    try:
        vcf_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        vcf_text = raw_bytes.decode("latin-1")

    summary = import_contacts_vcf(vcf_text)
    return {"success": True, **summary}


# --- Spotify OAuth 2.0 PKCE & Account Status Endpoints ---

class SpotifyClientConfigRequest(BaseModel):
    client_id: str = Field(..., min_length=8)


@router.get("/spotify/status")
async def get_spotify_status_endpoint():
    """Return non-secret Spotify connection and Free vs Premium mode status."""
    from app.mcp_servers.spotify.auth import get_spotify_auth_status
    return get_spotify_auth_status()


@router.post("/spotify/client-config")
async def save_spotify_client_config(req: SpotifyClientConfigRequest):
    """Save Spotify Developer App Client ID from UI settings into SQLite."""
    from app.mcp_servers.spotify.auth import get_spotify_auth_status, save_client_id
    save_client_id(req.client_id)
    return {"success": True, "status": get_spotify_auth_status()}


@router.get("/spotify/auth-url")
async def get_spotify_auth_url(client_id: str | None = None):
    """Generate an OAuth 2.0 PKCE consent URL for connecting Free or Premium Spotify accounts."""
    from app.mcp_servers.spotify.auth import create_pkce_auth_url
    try:
        return create_pkce_auth_url(client_id_override=client_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/spotify/callback", response_class=HTMLResponse)
async def spotify_oauth_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
):
    """Handle Spotify OAuth PKCE redirect, detect account tier via /v1/me, and store tokens."""
    from app.mcp_servers.spotify.auth import exchange_pkce_callback

    if error:
        return HTMLResponse(
            f"<html><body style='background:#0b1120;color:#fca5a5;font-family:sans-serif;padding:40px;'>"
            f"<h2>Spotify authorization denied</h2><p>{error}</p></body></html>",
            status_code=400,
        )

    try:
        info = exchange_pkce_callback(code or "", state or "")
        tier_label = "Premium Web API" if info["product"] == "premium" else "Free (Local Media Controls)"
        return HTMLResponse(
            f"<html><body style='background:#0b1120;color:#e2e8f0;font-family:sans-serif;padding:40px;'>"
            f"<h2 style='color:#22d3ee;'>Spotify Connected</h2>"
            f"<p>Signed in as <b>{info['display_name']}</b> &mdash; Tier: <b>{tier_label}</b>.</p>"
            f"<p>You can close this tab and return to Rufus.</p></body></html>"
        )
    except Exception as exc:
        return HTMLResponse(
            f"<html><body style='background:#0b1120;color:#fca5a5;font-family:sans-serif;padding:40px;'>"
            f"<h2>Spotify connection failed</h2><p>{exc}</p></body></html>",
            status_code=400,
        )


@router.post("/spotify/disconnect")
async def disconnect_spotify_endpoint():
    """Clear stored Spotify OAuth tokens cleanly."""
    from app.mcp_servers.spotify.auth import disconnect_spotify, get_spotify_auth_status
    disconnect_spotify()
    return {"success": True, "status": get_spotify_auth_status()}


