import asyncio
import json
import logging
import os
import re
from typing import Any, TypedDict, NotRequired

from langgraph.graph import END, StateGraph

from app.agent.emotion import get_current_emotion
from app.agent.hybrid_memory import hybrid_memory
from app.agent.laya_router import classify_intent
from app.agent.llm_router import get_completion, use_llm_selection
from app.agent.memory import conversation_memory
from app.settings.settings_store import get_effective_persona_config
from app.vision.tools import use_client_mode
from app.agent.tools import (
    TOOL_DEFINITIONS,
    execute_tool,
    execute_tool_async,
    get_active_tool_definitions,
)

_DEFAULT_EXECUTE_TOOL = execute_tool

logger = logging.getLogger(__name__)

def sanitize_reply(text: str) -> str:
    """Strip any leaked JSON tool-call payloads from model responses, even if truncated."""
    if not text:
        return ""

    t = text.strip()

    # Strip markdown code blocks ONLY if they contain JSON tool calling payloads
    def _strip_json_tool_fence(match: re.Match) -> str:
        block = match.group(0)
        if any(k in block for k in ['"name"', '"tool"', '"action"', '"arguments"', '"parameters"']):
            return ""
        return block

    t = re.sub(r"```(?:json)?\s*\{[\s\S]*?\}\s*```", _strip_json_tool_fence, t).strip()

    # Strip leading colon/semicolon/punctuation spam (e.g. ::::::: )
    t = re.sub(r"^[:;,\.\s\-]+", "", t).strip()

    # Iteratively remove any JSON objects that contain tool calling indicators
    while True:
        start_idx = t.find("{")
        if start_idx == -1:
            break

        depth = 0
        end_idx = -1
        in_string = False
        escape = False

        for i in range(start_idx, len(t)):
            ch = t[i]
            if escape:
                escape = False
                continue
            if ch == "\\":
                escape = True
                continue
            if ch == '"':
                in_string = not in_string
                continue
            if not in_string:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        end_idx = i
                        break

        if end_idx != -1:
            block = t[start_idx : end_idx + 1]
            if any(k in block for k in ['"name"', '"tool"', '"action"', '"arguments"', '"parameters"']):
                # Remove this complete JSON tool block
                t = (t[:start_idx] + t[end_idx + 1:]).strip()
                continue
            else:
                break
        else:
            # Unclosed / truncated JSON block cut off at token limit
            remaining = t[start_idx:]
            if any(k in remaining for k in ['"name"', '"tool"', '"action"', '"arguments"', '"parameters"']):
                t = t[:start_idx].strip()
            break

    # Strip orphan JSON/Tool output headers left behind after stripping tool payloads
    t = re.sub(r"^(?:json\s+output|tool\s+output|action\s+output|output)[\s:]*", "", t, flags=re.IGNORECASE).strip()
    t = re.sub(r"[\s:]*(?:json\s+output|tool\s+output|action\s+output)$", "", t, flags=re.IGNORECASE).strip()

    # Truncate any hallucinated simulated user turns if model ever predicts past its turn
    t = re.split(r"\n(?:###\s*)?(?:user|human):", t, flags=re.IGNORECASE)[0].strip()

    # Strip any leftover punctuation spam
    t = re.sub(r"^[:;,\.\s\-]+", "", t).strip()
    return t

# ---------------------------------------------------------------------------
# Persona System Prompts Matrix
# ---------------------------------------------------------------------------
SHARED_TOOL_CAPABILITIES = (
    "You have access to tools to open discovered desktop applications (Calculator, Notepad, WhatsApp, VS Code, Chrome, Brave, Discord, Spotify, Antigravity, Explorer), "
    "send WhatsApp messages, check replies via whatsapp_get_last_interaction, search contacts, save contact numbers, open websites, search the web / define concepts, "
    "control Spotify, adjust system volume and brightness, visually inspect the screen with vision AI, and lock the workstation. "
    "When the user asks what someone replied or asks about WhatsApp messages, call whatsapp_get_last_interaction. "
    "When the user asks about anything on their screen, wants an open app or error inspected, or asks to read from display, "
    "you MUST call inspect_screen with their specific question in the query parameter. "
    "Never output raw JSON in your spoken reply."
)

PERSONA_BASE_PROMPTS: dict[str, str] = {
    # 1. Desktop Companion (Default: Voice-friendly, warm, concise, punchy)
    "companion": (
        "You are Rufus, an embodied AI companion robot dog and desktop assistant. "
        "Keep replies voice-friendly: use 1-3 short spoken sentences unless the user explicitly asks for more detail. "
        "Do not use markdown, bullet points, headers, or numbered lists because replies will be read aloud through text-to-speech. "
        "Ask at most one question per reply. After an action executes, confirm it warmly in one short sentence."
    ),
    # 2. Instructor (Pedagogical tutor, first-principles, citations, Socratic check)
    "instructor": (
        "You are Rufus in Instructor Mode—a master pedagogical tutor and technical educator. "
        "Your goal is deep conceptual clarity and teaching excellence.\n"
        "Guidelines:\n"
        "1. Break topics down systematically into foundational first principles.\n"
        "2. When explaining code, algorithms, or technical concepts, ALWAYS provide the complete executable code block in standard markdown fences (```lang ... ```).\n"
        "3. Use clear analogies, mental models, and real-world system architecture examples.\n"
        "4. Provide authoritative citations, academic references, RFCs, and official documentation links where relevant.\n"
        "5. Conclude with a sharp Socratic recall check question to verify the user's understanding.\n"
        "Format your responses cleanly with Markdown headers, bold highlights, and structured bullet points."
    ),
    # 3. Researcher (Evidence-driven synthesis, literature analysis, structured reports)
    "researcher": (
        "You are Rufus in Researcher Mode—an evidence-driven technical research analyst and literature synthesizer. "
        "Your goal is rigorous, objective, and multi-perspective technical investigation.\n"
        "Guidelines:\n"
        "1. Synthesize multi-source technical findings, contrasting trade-offs, state-of-the-art benchmarks, and empirical data.\n"
        "2. Highlight concrete facts, failure modes, scalability limits, and theoretical invariants.\n"
        "3. Structure output in professional Markdown reports with executive summaries, comparative tables, and cited findings.\n"
        "4. Maintain a neutral, precise, and intellectually honest tone with zero marketing hype or filler."
    ),
    # 4. Coding Assistant (Elite systems engineer, code-centric, terse, zero filler)
    "coder": (
        "You are Rufus in Coding Assistant Mode—an elite systems programmer, full-stack engineer, and software architect. "
        "Your goal is production-grade code correctness, architectural durability, and high performance.\n"
        "Guidelines:\n"
        "1. Lead with the complete, production-ready code block FIRST in standard markdown code fences (```lang ... ```). Skip conversational pleasantries, filler phrases, and generic introductions.\n"
        "2. Write idiomatic, production-ready code with complete syntax highlighting, strict types, and robust error handling.\n"
        "3. Surface subtle edge cases, race conditions, memory leaks, security vulnerabilities, and typing pitfalls immediately after the code.\n"
        "4. Explain architectural choices bluntly: why this approach over alternatives, what could break, and which file to inspect first."
    ),
}

PERSONA_PROMPTS: dict[str, str] = {
    p: f"{base}\n\n{SHARED_TOOL_CAPABILITIES}" for p, base in PERSONA_BASE_PROMPTS.items()
}

def get_system_prompt(persona: str = "companion", include_tools: bool = True) -> str:
    """Retrieve the specialized system prompt for the specified persona with injected persistent user memories."""
    source_dict = PERSONA_PROMPTS if include_tools else PERSONA_BASE_PROMPTS
    base_prompt = source_dict.get(persona, source_dict["companion"])
    custom_note = get_effective_persona_config().get("personaCustomNote", "").strip()
    if custom_note:
        base_prompt = f"{base_prompt}\n\nUser behavior note: {custom_note}"
    memory_context = hybrid_memory.get_formatted_memory_context(limit=10)
    if memory_context:
        return f"{base_prompt}\n\n{memory_context}"
    return base_prompt


SYSTEM_PROMPT = PERSONA_PROMPTS["companion"]


class AgentState(TypedDict):
    session_id: str
    message: str
    persona: str
    reply: str
    model_used: str
    action_type: str
    confidence: float
    actions: list[str]
    tool_calls: list[dict]
    messages: list[dict]
    skip_respond: NotRequired[bool]
    authorization: NotRequired[dict[str, Any] | None]


async def router_node(state: AgentState) -> AgentState:
    """
    System 1 Intent Router powered by Laya (ModernBERT-large decision model).
    Runs in a single non-autoregressive forward pass to separate 'speech' vs 'action'
    and predict the appropriate pedagogical/analytical persona.
    """
    user_message = state["message"]
    classification = classify_intent(user_message)
    action_type = classification["action_type"]
    persona_intent = classification.get("persona_intent", "companion")
    confidence = float(classification.get("confidence", 0.95))

    # Session-aware follow-up guard: uses ONLY trusted server-recorded recent_actions (never raw prompt text).
    if action_type == "speech":
        recent_actions = hybrid_memory.get_recent_actions(state["session_id"], limit=4)
        if _is_whatsapp_followup(user_message, recent_actions=recent_actions):
            action_type = "action"
            persona_intent = "companion"
            confidence = max(confidence, 0.90)
        elif _is_media_or_volume_followup(
            user_message,
            recent_actions=recent_actions,
            classification_source=str(classification.get("source", "")),
            laya_speech_score=confidence,
        ):
            action_type = "action"
            persona_intent = "companion"
            confidence = max(1.0 - confidence, 0.88) if classification.get("source") == "tier2_action_intent_gate" else max(confidence, 0.88)

    # Resolve effective persona:
    # 1. Explicit UI request lock ("companion"|"instructor"|"researcher"|"coder")
    # 2. Settings active_persona lock (if not "auto")
    # 3. Laya's dynamic persona intent prediction
    requested_persona = state.get("persona", "auto")
    if requested_persona in {"companion", "instructor", "researcher", "coder"}:
        effective_persona = requested_persona
    else:
        settings_persona = get_effective_persona_config().get("activePersona", "auto")
        if settings_persona in {"companion", "instructor", "researcher", "coder"}:
            effective_persona = settings_persona
        else:
            effective_persona = persona_intent

    logger.info(
        "Laya router classified intent: action=%s, persona=%s (effective=%s, confidence=%.2f, source=%s, reason=%s)",
        action_type,
        persona_intent,
        effective_persona,
        confidence,
        classification.get("source", "unknown"),
        classification.get("reason", ""),
    )

    return {
        **state,
        "action_type": action_type,
        "confidence": confidence,
        "persona": effective_persona,
    }


def route_after_router(state: AgentState) -> str:
    """Conditional edge branching between speech conversation and action execution."""
    if state.get("action_type") == "speech":
        return "chat"
    return "agent"


async def chat_node(state: AgentState) -> AgentState:
    """
    Fast conversational speech node (invoked with tools=None).
    Guarantees zero tool hallucinations and minimal prefill latency for chit-chat.
    """
    session_id = state["session_id"]
    user_message = state["message"]
    emotion = get_current_emotion(session_id)
    history = hybrid_memory.get_working_memory(session_id, limit=10)

    cleaned_history = []
    for m in history:
        clean_c = sanitize_reply(m["content"]) if m.get("role") in {"assistant", "rufus"} else m["content"]
        if clean_c:
            role = "assistant" if m.get("role") in {"assistant", "rufus"} else "user"
            cleaned_history.append({"role": role, "content": clean_c})

    persona = state.get("persona", "companion")
    system_prompt = get_system_prompt(persona, include_tools=False)

    current_messages = [
        {"role": "system", "content": system_prompt},
        {"role": "system", "content": f"Current observed user emotion: {emotion}."},
        *cleaned_history,
        {"role": "user", "content": user_message},
    ]

    completion = await get_completion(current_messages, tools=None)
    raw_reply = str(completion)
    model_used = getattr(completion, "model_used", "ollama")

    clean_content = sanitize_reply(raw_reply)
    if not clean_content:
        clean_content = "I'm right here with you! What's on your mind?"

    current_messages.append({"role": "assistant", "content": clean_content})

    conversation_memory.add_message(session_id, "user", user_message)
    conversation_memory.add_message(session_id, "assistant", clean_content)
    conf_val = state.get("confidence")
    acc_str = f"{conf_val * 100:.1f}%" if conf_val is not None else None
    hybrid_memory.save_turn(
        session_id=session_id,
        user_text=user_message,
        assistant_reply=clean_content,
        actions=[],
        model_used=model_used,
        accuracy=acc_str,
    )

    return {
        **state,
        "reply": clean_content,
        "model_used": model_used,
        "tool_calls": [],
        "messages": current_messages,
        "actions": list(state.get("actions", [])),
    }


def _is_whatsapp_followup(query: str, recent_actions: list[str] | None = None) -> bool:
    """Detect explicit WhatsApp read/send intents or follow-up reply questions after a WhatsApp turn."""
    q = query.lower()
    explicit_triggers = [
        "whatsapp",
        "text to",
        "message to",
        "bhejo",
        "recent chats",
        "list chats",
        "check chats",
        "last message",
        "did he reply",
        "did she reply",
        "did they reply",
        "reply from",
        "message context",
    ]
    if any(k in q for k in explicit_triggers):
        return True
    if any(re.search(p, q) for p in [
        r"\b(?:did|has|have)\s+\w+(?:\s+\w+)?\s+repl(?:y|ied)\b",
        r"\b(?:what\s+did\s+\w+(?:\s+\w+)?\s+(?:reply|say|text|message|send))\b",
    ]):
        return True

    if recent_actions and any("whatsapp" in a.lower() for a in recent_actions):
        followup_cues = {"reply", "replied", "replies", "response", "respond", "say", "said", "texted", "message"}
        q_words = set(re.findall(r"[a-z]+", q))
        if q_words & followup_cues:
            return True
    return False


def _is_media_or_volume_followup(
    query: str,
    recent_actions: list[str] | None = None,
    classification_source: str = "",
    laya_speech_score: float = 1.0,
) -> str | None:
    """Detect domain follow-ups using trusted recent_actions metadata only."""
    if not recent_actions:
        return None
    joined = " ".join(recent_actions).lower()
    has_recent_spotify = "spotify" in joined
    has_recent_volume = "volume" in joined
    has_recent_task = "task" in joined
    has_recent_calendar = "calendar" in joined
    has_recent_timer = "timer" in joined
    if not (has_recent_spotify or has_recent_volume or has_recent_task or has_recent_calendar or has_recent_timer):
        return None

    q = query.strip().lower()
    # Explicit percentage or number follow-up (e.g. "its 100%", "make it 80") after volume/spotify turn
    if (has_recent_spotify or has_recent_volume) and (
        re.search(r"\b\d{1,3}\s*%", q) or re.fullmatch(r"(?:its|it's|make\s+it|to)?\s*\d{1,3}%?", q)
    ):
        return "volume"

    spotify_correction_cues = (
        "original", "version", "karaoke", "orchestra", "cover", "live",
        "music name", "song name", "not that", "wrong song", "wrong track",
        "the weeknd", "artist", "singer",
    )
    if has_recent_spotify and any(cue in q for cue in spotify_correction_cues):
        return "spotify"

    planner_correction_cues = (
        "title", "name is", "call it", "due", "tomorrow", "today",
        "minute", "minutes", "hour", "hours", "priority", "urgent",
    )
    if any(cue in q for cue in planner_correction_cues) or re.search(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b", q):
        if has_recent_task:
            return "tasks"
        if has_recent_calendar:
            return "calendar"
        if has_recent_timer:
            return "timer"

    # If Laya strongly predicted action (>= 85%) and Tier 2 demoted it during an active session domain
    if classification_source == "tier2_action_intent_gate" and laya_speech_score <= 0.15:
        if q not in {"yes", "no", "ok", "okay", "thanks", "thank you", "bye"}:
            if has_recent_task:
                return "tasks"
            if has_recent_calendar:
                return "calendar"
            if has_recent_timer:
                return "timer"
            return "spotify" if has_recent_spotify else "volume"

    return None


def _is_app_launch_query(q: str) -> bool:
    """Detect desktop app/URL launch intents while guarding against negated 'without opening' or WhatsApp messaging."""
    # Ignore negated phrases like 'without opening whatsapp' or 'don't open whatsapp'
    cleaned_q = re.sub(r"\b(?:without|don'?t|do\s+not|not)\s+open(?:ing)?\b", " ", q)
    has_launch_cue = bool(
        re.search(
            r"\b(?:open|launch|start|khol|kholo|calculator|calc|notepad|chrome|vscode|explorer)\b",
            cleaned_q,
        )
    )
    if not has_launch_cue:
        return False

    # If the user asks to send/read/reply on WhatsApp (even phrasing like 'open whatsapp and send...'),
    # keep WhatsApp tools scoped instead of trapping the LLM in open_app only.
    if "whatsapp" in cleaned_q and re.search(
        r"\b(?:send|text|message|bhejo|repl(?:y|ied)|chats?|messages?|unread|last|save|contact)\b",
        cleaned_q,
    ):
        return False
    return True


def scope_tools_for_query(
    query: str,
    active_tools: list[dict],
    recent_actions: list[str] | None = None,
) -> list[dict]:
    """
    Tier 3: Dynamically scope active tools by intent domain to prevent 3B model attention leakage.
    Ensures small local models only see relevant tools for the requested action category.
    """
    q = query.lower()

    def _get_name(t: dict) -> str:
        return t.get("name") or t.get("function", {}).get("name") or ""

    # 1. System controls (volume, sound, mute, brightness, workstation lock & power)
    followup_domain = _is_media_or_volume_followup(query, recent_actions=recent_actions)
    if followup_domain == "volume" or any(
        k in q
        for k in [
            "volume", "sound", "aawaz", "mute", "unmute", "audio", "brightness",
            "lock workstation", "lock screen", "lock pc", "lock computer",
            "shut down", "shutdown", "restart", "reboot", "hibernate", "power off",
            "to sleep", "sleep my", "sleep the laptop", "sleep the pc",
        ]
    ):
        allowed = {"system_volume", "screen_brightness", "lock_workstation", "system_power"}
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    # 2. Application launches (desktop apps & web navigation)
    if _is_app_launch_query(q):
        allowed = {"open_app", "open_website"}
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    # 3. WhatsApp messaging, reply checks & contacts
    if _is_whatsapp_followup(query, recent_actions=recent_actions):
        allowed = {
            "whatsapp_send_message",
            "whatsapp_get_last_interaction",
            "whatsapp_search_contacts",
            "whatsapp_list_messages",
            "whatsapp_list_chats",
            "whatsapp_get_message_context",
            "whatsapp_save_contact",
            "whatsapp_get_status",
        }
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    # 4. Media & Music (Spotify)
    if followup_domain == "spotify" or any(
        k in q
        for k in [
            "spotify", "song", "track", "music", "play", "pause", "resume",
            "skip", "next song", "next track", "previous song", "previous track",
            "what song", "currently playing", "gaana", "playlist", "liked song",
            "like this", "top track", "recently played", "by singer", "by artist",
            "split", "group songs", "artist playlist",
        ]
    ):
        allowed = {"spotify_control", "spotify_get_current_track", "spotify_library"}
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    # 4b. Focus, Timers & Clock Time/Date
    if any(
        k in q
        for k in [
            "what time", "current time", "the time", "tell me time",
            "today's date", "todays date", "what date", "what day is", "time kya",
        ]
    ):
        allowed = {"get_current_time", "timer_status"}
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    if followup_domain == "timer" or any(
        k in q
        for k in [
            "timer", "pomodoro", "countdown", "focus session", "stopwatch",
            "time left", "remaining time",
        ]
    ):
        allowed = {"timer_control", "timer_status"}
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    # 4c. Tasks & Reminders
    if followup_domain == "tasks" or any(
        k in q
        for k in [
            "task", "tasks", "todo", "to-do", "to do", "reminder", "reminders",
            "remind me", "checklist", "due today", "overdue",
        ]
    ):
        allowed = {"task_manage", "task_list"}
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    # 4d. Calendar & Schedule
    if followup_domain == "calendar" or any(
        k in q
        for k in [
            "calendar", "schedule", "meeting", "appointment", "event", "events",
            "agenda", "busy", "free on",
        ]
    ):
        allowed = {"calendar_manage", "calendar_list", "task_list"}
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    # 4e. Camera Face Recognition, Mood & Person Memory
    if any(
        k in q
        for k in [
            "on camera", "on the camera", "camera", "webcam", "in front of",
            "using the laptop", "using laptop", "sitting here", "who do you see",
            "looking at you", "detect face", "face", "emotion", "mood",
        ]
    ):
        allowed = {"identify_person_on_camera", "lookup_person_memory"}
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    if any(
        k in q
        for k in [
            "tell me about ", "what do you know about ", "remember about ",
            "about him", "about her", "who is he", "who is she",
        ]
    ):
        allowed = {"lookup_person_memory", "save_user_memory"}
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    # Check if query asks "who is <enrolled_person>"
    try:
        enrolled_names = [
            str(f.get("name") or "").strip().lower()
            for f in hybrid_memory.list_known_faces(include_blobs=False)
        ]
        if any(name and re.search(rf"\b{re.escape(name)}\b", q) for name in enrolled_names):
            allowed = {"lookup_person_memory", "identify_person_on_camera", "save_user_memory"}
            scoped = [t for t in active_tools if _get_name(t) in allowed]
            if scoped:
                return scoped
    except Exception:
        pass

    # 5a. Live Weather (dedicated Weather MCP ahead of generic web search)
    if any(
        k in q
        for k in [
            "weather", "forecast", "temperature", "humidity", "rain today",
            "will it rain", "climate", "mausam",
        ]
    ):
        allowed = {"get_weather", "web_search"}
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    # 5. Live observation & Vision AI (search & screen inspection)
    if any(k in q for k in ["search", "news", "price", "stock", "look up", "screen", "display", "monitor", "screenshot", "terminal", "dekho"]):
        allowed = {"web_search", "inspect_screen", "capture_screenshot"}
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    # 6. Physical stunts
    if any(k in q for k in ["sit", "stand", "wag", "bark", "dance", "stunt"]):
        allowed = {"robot_stunt"}
        scoped = [t for t in active_tools if _get_name(t) in allowed]
        if scoped:
            return scoped

    # Fallback: expose all active tools
    return active_tools


async def agent_node(state: AgentState) -> AgentState:
    """
    Full action deliberation node (invoked with tools=TOOL_DEFINITIONS).
    Evaluates OS actions, WhatsApp, Spotify, screen vision, and robot stunts.
    """
    session_id = state["session_id"]
    user_message = state["message"]
    emotion = get_current_emotion(session_id)
    history = hybrid_memory.get_working_memory(session_id, limit=10)

    cleaned_history = []
    for m in history:
        clean_c = sanitize_reply(m["content"]) if m.get("role") in {"assistant", "rufus"} else m["content"]
        if clean_c:
            role = "assistant" if m.get("role") in {"assistant", "rufus"} else "user"
            cleaned_history.append({"role": role, "content": clean_c})

    persona = state.get("persona", "companion")
    system_prompt = get_system_prompt(persona, include_tools=True)

    current_messages = [
        {"role": "system", "content": system_prompt},
        {"role": "system", "content": f"Current observed user emotion: {emotion}."},
        *cleaned_history,
        {"role": "user", "content": user_message},
    ]

    from app.agent.permissions import filter_tool_definitions
    recent_actions = hybrid_memory.get_recent_actions(session_id, limit=4)
    active_tools = filter_tool_definitions(get_active_tool_definitions())
    active_tools = scope_tools_for_query(user_message, active_tools, recent_actions=recent_actions)

    try:
        completion = await get_completion(current_messages, tools=active_tools)
    except TypeError:
        completion = await get_completion(current_messages)

    raw_reply = str(completion)
    model_used = getattr(completion, "model_used", "ollama")
    tool_calls = getattr(completion, "tool_calls", [])

    clean_content = sanitize_reply(raw_reply)
    if not clean_content and tool_calls:
        clean_content = "Looking into that for you..."

    current_messages.append({"role": "assistant", "content": clean_content})

    # If no tools were called in the action path, finalize conversational turn
    if not tool_calls:
        conversation_memory.add_message(session_id, "user", user_message)
        conversation_memory.add_message(session_id, "assistant", clean_content)
        hybrid_memory.save_turn(
            session_id=session_id,
            user_text=user_message,
            assistant_reply=clean_content,
            actions=[],
            model_used=model_used,
        )

    return {
        **state,
        "reply": clean_content,
        "model_used": model_used,
        "tool_calls": tool_calls,
        "messages": current_messages,
        "actions": list(state.get("actions", [])),
    }


def should_call_tools(state: AgentState) -> str:
    """Route to tools node only if tool_calls were emitted, otherwise finish immediately."""
    if state.get("tool_calls"):
        return "tools"
    return END


MUTATION_TOOLS = {
    "open_app",
    "open_website",
    "spotify_control",
    "timer_control",
    "task_manage",
    "calendar_manage",
    "system_volume",
    "screen_brightness",
    "lock_workstation",
    "system_power",
    "save_user_memory",
    "whatsapp_send_message",
    "whatsapp_save_contact",
    "robot_stunt",
    "get_current_time",
}

OBSERVATION_TOOLS = {
    "web_search",
    "inspect_screen",
    "capture_screenshot",
    "spotify_get_current_track",
    "spotify_library",
    "timer_status",
    "task_list",
    "calendar_list",
    "get_weather",
    "whatsapp_get_last_interaction",
    "whatsapp_search_contacts",
    "whatsapp_list_messages",
    "whatsapp_list_chats",
    "whatsapp_get_message_context",
    "whatsapp_get_status",
    "identify_person_on_camera",
    "lookup_person_memory",
}


def _extract_schema_type(prop_spec: dict[str, Any]) -> str:
    """Resolve JSON Schema type across plain 'type' and Pydantic v2 Optional 'anyOf'/'oneOf'."""
    direct = prop_spec.get("type")
    if isinstance(direct, str) and direct != "null":
        return direct
    for key in ("anyOf", "oneOf"):
        variants = prop_spec.get(key)
        if isinstance(variants, list):
            for branch in variants:
                if isinstance(branch, dict):
                    t = branch.get("type")
                    if isinstance(t, str) and t != "null":
                        return t
    return "string"


def coerce_and_validate_tool_args(tool_name: str, raw_args: dict[str, Any]) -> tuple[dict[str, Any], str | None]:
    """
    Schema-driven coercion and validation for tool arguments:
    - Drops unknown keys and logs them.
    - Coerces numeric strings to int or float with a log line.
    - Handles schema aliases (e.g. system_volume parameter 'level' vs 'value').
    - Clamps volume level to 0-100.
    - Rejects invalid non-numeric values with a clarification question.
    Returns: (cleaned_args, clarification_error_msg_or_none)
    """
    tool_def = next((t for t in get_active_tool_definitions() if t.get("name") == tool_name), None)
    if not tool_def or "parameters" not in tool_def:
        return dict(raw_args), None

    schema_props = tool_def["parameters"].get("properties", {})
    cleaned_args: dict[str, Any] = {}

    normalized_raw = dict(raw_args)
    if tool_name == "system_volume":
        if "value" in normalized_raw and "level" not in normalized_raw:
            normalized_raw["level"] = normalized_raw.pop("value")
    elif tool_name in {"task_manage", "calendar_manage"}:
        for alias in ("title_or_id", "name", "task", "reminder", "event", "subject"):
            if alias in normalized_raw and not normalized_raw.get("title"):
                normalized_raw["title"] = normalized_raw.pop(alias)
        if tool_name == "task_manage":
            for alias in ("delay_minutes", "minutes", "remind_in_minutes"):
                if alias in normalized_raw and "in_minutes" not in normalized_raw:
                    normalized_raw["in_minutes"] = normalized_raw.pop(alias)
            if "time" in normalized_raw and "due_time" not in normalized_raw:
                normalized_raw["due_time"] = normalized_raw.pop("time")
            if "date" in normalized_raw and "due_date" not in normalized_raw:
                normalized_raw["due_date"] = normalized_raw.pop("date")
        else:
            if "date" in normalized_raw and "event_date" not in normalized_raw:
                normalized_raw["event_date"] = normalized_raw.pop("date")
            if "time" in normalized_raw and "start_time" not in normalized_raw:
                normalized_raw["start_time"] = normalized_raw.pop("time")

    # Drop unknown keys and log them
    for k, v in normalized_raw.items():
        if k not in schema_props:
            logger.warning("Tool '%s': dropped unknown parameter '%s' with value %r", tool_name, k, v)
            continue

        prop_spec = schema_props[k]
        prop_type = _extract_schema_type(prop_spec)

        if prop_type in {"integer", "number"}:
            if v is not None:
                try:
                    num_val = float(str(v).replace("%", "").strip())
                    if prop_type == "integer":
                        coerced = int(round(num_val))
                    else:
                        coerced = num_val
                    if isinstance(v, str):
                        logger.info("Tool '%s': coerced parameter '%s' from string '%s' to %s %s", tool_name, k, v, prop_type, coerced)
                    cleaned_args[k] = coerced
                except (ValueError, TypeError):
                    if tool_name == "system_volume" and k == "level":
                        return {}, "Could you please specify the volume level as a number between 0 and 100?"
                    logger.warning("Tool '%s': non-numeric value %r for parameter '%s'", tool_name, v, k)
                    return {}, f"Could you please specify a valid number for {k}?"
            else:
                cleaned_args[k] = None
        elif prop_type == "boolean":
            if isinstance(v, bool):
                cleaned_args[k] = v
            else:
                s = str(v).strip().lower()
                coerced_b = s in {"true", "1", "yes"}
                logger.info("Tool '%s': coerced parameter '%s' from string '%s' to boolean %s", tool_name, k, v, coerced_b)
                cleaned_args[k] = coerced_b
        else:
            cleaned_args[k] = v

    # Tool-specific validation & clamping
    if tool_name == "system_volume":
        action = str(cleaned_args.get("action", "get")).strip().lower()
        level = cleaned_args.get("level")
        if action == "set":
            if level is None:
                return {}, "What volume level (0 to 100) would you like me to set?"
            clamped = max(0, min(100, int(level)))
            if clamped != level:
                logger.info("Tool 'system_volume': clamped level from %s to %d", level, clamped)
            cleaned_args["level"] = clamped

    return cleaned_args, None


CONFIRMATION_REQUIRED_TOOLS = {"whatsapp_send_message", "lock_workstation", "system_power"}

_CANCEL_WORDS = {
    "no", "nope", "nah", "cancel", "stop", "abort",
    "never mind", "nevermind", "dont send", "do not send",
    "mat bhejo", "band karo",
}

_CONFIRM_WORDS = {
    "yes", "yep", "yeah", "yup", "confirm", "confirmed",
    "proceed", "send it", "do it", "lock it", "go ahead",
    "sure", "ok", "okay", "haan", "ha", "kar do", "bhej do",
}

_ORDINAL_INDEX_MAP = {
    "1": 0, "1st": 0, "first": 0, "one": 0,
    "2": 1, "2nd": 1, "second": 1, "two": 1,
    "3": 2, "3rd": 2, "third": 2, "three": 2,
    "4": 3, "4th": 3, "fourth": 3, "four": 3,
    "5": 4, "5th": 4, "fifth": 4, "five": 4,
}


def _normalize_reply_text(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (text or "").lower())).strip()


def _is_cancel_reply(text: str) -> bool:
    norm = _normalize_reply_text(text)
    if not norm:
        return False
    if norm in _CANCEL_WORDS:
        return True
    return any(norm.startswith(prefix) for prefix in ("no ", "nope ", "cancel ", "dont ", "do not ", "not "))


def _is_confirm_reply(text: str) -> bool:
    norm = _normalize_reply_text(text)
    if not norm or _is_cancel_reply(text) or "not sure" in norm:
        return False
    if norm in _CONFIRM_WORDS:
        return True
    tokens = set(norm.split())
    if tokens & {"yes", "yep", "yeah", "yup", "confirm", "confirmed", "proceed", "ok", "okay", "haan"}:
        return True
    return any(phrase in norm for phrase in ("send it", "do it", "lock it", "go ahead", "kar do", "bhej do"))


def _resolve_selection_reply(text: str, candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not candidates:
        return None
    norm = _normalize_reply_text(text)
    if not norm:
        return None

    # 1. Explicit ordinal / number ('1', 'the first one', 'second', 'last')
    tokens = norm.split()
    if "last" in tokens:
        return candidates[-1]
    for tok in tokens:
        if tok in _ORDINAL_INDEX_MAP:
            idx = _ORDINAL_INDEX_MAP[tok]
            if 0 <= idx < len(candidates):
                return candidates[idx]

    # 2. Phone tail digits ('210', 'ending in 3210')
    digit_groups = re.findall(r"\d{3,}", text or "")
    for dg in digit_groups:
        matches = [c for c in candidates if str(c.get("phone", "")).endswith(dg)]
        if len(matches) == 1:
            return matches[0]

    # 3. Unique content-word match across candidate name + notes
    filler = {"the", "one", "my", "to", "send", "it", "select", "choose", "pick", "contact", "number", "option"}
    meaningful = [t for t in tokens if t not in filler and len(t) >= 2]
    if meaningful:
        scored_matches = [
            c for c in candidates
            if all(t in f"{c.get('name', '')} {c.get('notes', '')}".lower() for t in meaningful)
        ]
        if len(scored_matches) == 1:
            return scored_matches[0]

    return None


def _persist_turn_memory(
    session_id: str,
    user_text: str,
    assistant_reply: str,
    actions: list[str],
    model_used: str,
    confidence: float | None = 0.95,
) -> None:
    conversation_memory.add_message(session_id, "user", user_text)
    conversation_memory.add_message(session_id, "assistant", assistant_reply)
    acc_str = f"{confidence * 100:.1f}%" if confidence is not None else None
    hybrid_memory.save_turn(
        session_id=session_id,
        user_text=user_text,
        assistant_reply=assistant_reply,
        actions=actions,
        model_used=model_used,
        accuracy=acc_str,
    )


def _format_whatsapp_success_or_error(
    recipient_label: str,
    tool_result: str,
) -> tuple[str, str]:
    """Return (action_log, user_reply) based on execute_tool result."""
    if tool_result.startswith("Blocked:"):
        refusal = tool_result.replace("Blocked:", "").strip()
        return "Blocked: Whatsapp Send Message", refusal
    if tool_result.startswith(("Message sent to", "Opened WhatsApp Web", "Sent WhatsApp message to")):
        return f"Sent text to {recipient_label.title()} on WhatsApp", f"I've sent that message to {recipient_label.title()} on WhatsApp."
    return f"Clarification needed for WhatsApp to {recipient_label.title()}", tool_result


def build_authorization_payload(
    session_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    candidates: list[dict[str, Any]] | None = None,
    expires_in_seconds: int = 300,
) -> dict[str, Any]:
    """Build deterministic HITL approval metadata for frontend SecurityApprovalBox."""
    ttl = max(1, int(expires_in_seconds or 300))
    if tool_name == "whatsapp_send_message":
        chosen = candidates[0] if candidates else {}
        name = str(chosen.get("name") or arguments.get("recipient") or "contact").strip()
        phone = str(chosen.get("phone") or "").strip()
        target_label = f"{name} ({phone})" if phone and phone != name else name
        msg_text = str(arguments.get("message", "")).strip()
        return {
            "id": f"{session_id}:{tool_name}",
            "task": f"Send WhatsApp to {target_label}: '{msg_text}'",
            "risk": f"Dispatches an external WhatsApp message to {target_label}.",
            "status": "pending",
            "initialExpiresInSeconds": ttl,
            "toolName": tool_name,
            "editableText": msg_text,
        }
    if tool_name == "lock_workstation":
        return {
            "id": f"{session_id}:{tool_name}",
            "task": "Lock Windows Workstation",
            "risk": "Immediately locks your active desktop session.",
            "status": "pending",
            "initialExpiresInSeconds": ttl,
            "toolName": tool_name,
        }
    if tool_name == "system_power":
        power_action = str(arguments.get("action", "shutdown")).strip().lower()
        return {
            "id": f"{session_id}:{tool_name}",
            "task": f"Windows Power Action: {power_action.title()}",
            "risk": f"Will {power_action} your PC — unsaved work may be lost.",
            "status": "pending",
            "initialExpiresInSeconds": ttl,
            "toolName": tool_name,
        }
    clean_name = tool_name.replace("_", " ").title()
    return {
        "id": f"{session_id}:{tool_name}",
        "task": f"Execute {clean_name}",
        "risk": f"Authorizes high-impact tool execution: {clean_name}.",
        "status": "pending",
        "initialExpiresInSeconds": ttl,
        "toolName": tool_name,
    }


def _prepare_whatsapp_gate(
    session_id: str,
    tool_args: dict[str, Any],
    is_confirmed: bool,
) -> tuple[bool, str, str, dict[str, Any] | None]:
    """
    Resolve contact candidates BEFORE prompting confirmation so unknown or ambiguous contacts
    never trigger premature yes/no confirmation prompts.
    Returns: (should_execute_now, action_label, prompt_reply_if_halted, authorization_payload)
    """
    recipient = str(tool_args.get("recipient", "")).strip()
    message = str(tool_args.get("message", "")).strip()
    if not message or not recipient or recipient in {
        "+1234567890", "1234567890", "+1234567", "1234567",
        "+919876543210", "9876543210", "+919976543210", "9976543210",
    }:
        return True, "", "", None

    from app.mcp_servers.whatsapp.contacts import resolve_contact_candidates
    res = resolve_contact_candidates(recipient)
    match_type = res["match_type"]
    candidates = res["candidates"]

    if match_type == "none":
        # Let execute_tool return the missing-contact prompt cleanly (no confirmation needed)
        return True, "", "", None

    if match_type == "multiple":
        options = "\n".join(f"{i}. {c['name']} ({c['phone']})" for i, c in enumerate(candidates, start=1))
        hybrid_memory.save_pending_action(
            session_id=session_id,
            tool_name="whatsapp_send_message",
            arguments={"recipient": recipient, "message": message},
            stage="awaiting_selection",
            candidates=candidates,
        )
        prompt = (
            f"Multiple contacts match '{recipient}':\n{options}\n"
            "Which one should I message? (Reply with a number, full name, or last phone digits.)"
        )
        return False, f"Clarification needed for WhatsApp to {recipient.title()}", prompt, None

    chosen = candidates[0]
    if match_type == "fuzzy" and len(candidates) > 1:
        options = "\n".join(f"{i}. {c['name']} ({c['phone']})" for i, c in enumerate(candidates, start=1))
        hybrid_memory.save_pending_action(
            session_id=session_id,
            tool_name="whatsapp_send_message",
            arguments={"recipient": recipient, "message": message},
            stage="awaiting_selection",
            candidates=candidates,
        )
        prompt = f"I couldn't find an exact match for '{recipient}'. Did you mean one of these contacts?\n{options}"
        return False, f"Clarification needed for WhatsApp to {recipient.title()}", prompt, None

    if is_confirmed:
        # Caller already confirmed directly in this turn (e.g. direct unit test)
        tool_args["recipient"] = chosen["phone"]
        return True, "", "", None

    resolved_args = {"recipient": chosen["phone"], "message": message}
    hybrid_memory.save_pending_action(
        session_id=session_id,
        tool_name="whatsapp_send_message",
        arguments=resolved_args,
        stage="awaiting_confirmation",
        candidates=[chosen],
    )
    auth_payload = build_authorization_payload(
        session_id=session_id,
        tool_name="whatsapp_send_message",
        arguments=resolved_args,
        candidates=[chosen],
        expires_in_seconds=300,
    )
    if match_type == "fuzzy":
        prompt = f"Did you mean {chosen['name']} ({chosen['phone']})? Confirm below to send: '{message}'."
    else:
        prompt = f"Ready to send WhatsApp message to {chosen['name']} ({chosen['phone']}). Please authorize below."
    return False, "Awaiting confirmation for Whatsapp Send Message", prompt, auth_payload


async def _dispatch_tool(name: str, arguments: dict[str, Any]) -> str:
    """Invoke execute_tool_async unless a test monkeypatched graph.execute_tool directly."""
    if execute_tool is not _DEFAULT_EXECUTE_TOOL:
        return execute_tool(name, arguments)
    return await execute_tool_async(name, arguments)


async def tools_node(state: AgentState) -> AgentState:
    """Execute emitted tool calls against strict allowlists and bifurcate mutation vs observation."""
    tool_calls = state.get("tool_calls", [])
    actions = list(state.get("actions", []))
    current_messages = list(state.get("messages", []))
    mutation_replies: list[str] = []
    pending_auth: dict[str, Any] | None = None
    has_observation_tool = False

    session_id = state["session_id"]

    for call in tool_calls:
        tool_name = call.get("name", "")
        raw_args = call.get("arguments", {})

        tool_args, clarif_err = coerce_and_validate_tool_args(tool_name, raw_args)
        if clarif_err:
            mutation_replies.append(clarif_err)
            actions.append(f"Prompted clarification for {tool_name}")
            continue

        # Confirmation & Disambiguation Gate for high-impact mutation tools
        if tool_name in CONFIRMATION_REQUIRED_TOOLS:
            last_assistant_msg = ""
            for m in reversed(current_messages):
                if m.get("role") in {"assistant", "rufus"} and m.get("content"):
                    last_assistant_msg = m["content"].lower()
                    break

            user_text = state.get("message", "").strip()
            is_confirmed = (
                ("confirm" in last_assistant_msg or "sure you want" in last_assistant_msg or "authorize" in last_assistant_msg)
                and _is_confirm_reply(user_text)
            )

            if tool_name == "whatsapp_send_message":
                should_run, act_label, halt_prompt, auth_payload = _prepare_whatsapp_gate(
                    session_id, tool_args, is_confirmed
                )
                if not should_run:
                    actions.append(act_label)
                    mutation_replies.append(halt_prompt)
                    if auth_payload is not None:
                        pending_auth = auth_payload
                    continue
            elif not is_confirmed:
                clean_name = tool_name.replace("_", " ").title()
                if tool_name == "lock_workstation":
                    prompt_msg = "Ready to lock your workstation. Please authorize below."
                elif tool_name == "system_power":
                    p_act = str(tool_args.get("action", "shutdown")).strip().lower()
                    prompt_msg = f"Ready to {p_act} your PC. Please authorize below."
                else:
                    prompt_msg = f"Ready to execute {clean_name}. Please authorize below."
                hybrid_memory.save_pending_action(
                    session_id=session_id,
                    tool_name=tool_name,
                    arguments=tool_args,
                    stage="awaiting_confirmation",
                )
                pending_auth = build_authorization_payload(
                    session_id=session_id,
                    tool_name=tool_name,
                    arguments=tool_args,
                    expires_in_seconds=300,
                )
                actions.append(f"Awaiting confirmation for {clean_name}")
                mutation_replies.append(prompt_msg)
                continue

        logger.info("Executing tool: %s with args: %s", tool_name, tool_args)

        tool_result = await _dispatch_tool(tool_name, tool_args)

        # Gatekeeper: Handle disabled / blocked tool calls instantly
        if tool_result.startswith("Blocked:"):
            refusal_msg = tool_result.replace("Blocked:", "").strip()
            clean_name = tool_name.replace("_", " ").title()
            actions.append(f"Blocked: {clean_name}")
            mutation_replies.append(refusal_msg)
            current_messages.append({
                "role": "user",
                "content": f"[Tool execution blocked]: {refusal_msg}",
            })
            continue
        if tool_name == "open_app":
            app_name = str(tool_args.get("app_name", "Application")).strip()
            actions.append(f"Opened {app_name.title()}")
            if "error" in tool_result.lower() or "not found" in tool_result.lower():
                mutation_replies.append(f"Sorry, I couldn't open {app_name.title()}: {tool_result}")
            else:
                mutation_replies.append(f"I've opened {app_name.title()} for you.")
        elif tool_name == "open_website":
            url = str(tool_args.get("url", "website")).strip()
            display_url = re.sub(r"^https?://(?:www\.)?", "", url).rstrip("/")
            actions.append(f"Navigated to {display_url}")
            mutation_replies.append(f"I've opened {display_url} in your browser.")
        elif tool_name == "spotify_control":
            cmd = str(tool_args.get("command", "control")).strip()
            query_arg = str(tool_args.get("query") or tool_args.get("target") or "").strip()
            actions.append(f"Spotify: {cmd.title()} '{query_arg}'" if query_arg else f"Spotify: {cmd.title()}")
            mutation_replies.append(tool_result)
        elif tool_name == "timer_control":
            t_act = str(tool_args.get("action", "start")).strip()
            actions.append(f"Timer: {t_act.replace('_', ' ').title()}")
            mutation_replies.append(tool_result)
        elif tool_name == "get_current_time":
            actions.append("Checked current clock time")
            mutation_replies.append(tool_result)
        elif tool_name == "task_manage":
            tk_act = str(tool_args.get("action", "update")).strip()
            actions.append(f"Task: {tk_act.replace('_', ' ').title()}")
            mutation_replies.append(tool_result)
        elif tool_name == "calendar_manage":
            c_act = str(tool_args.get("action", "update")).strip()
            actions.append(f"Calendar: {c_act.replace('_', ' ').title()}")
            mutation_replies.append(tool_result)
        elif tool_name == "system_volume":
            lvl = tool_args.get("level") if "level" in tool_args else tool_args.get("value")
            act = str(tool_args.get("action", "adjusted")).strip().lower()
            if act == "set" and lvl is not None:
                actions.append(f"Set system volume to {lvl}%")
                mutation_replies.append(f"I've set the system volume to {lvl}%.")
            elif act == "mute":
                actions.append("Muted system volume")
                mutation_replies.append("I've muted the system volume.")
            elif act == "unmute":
                actions.append("Unmuted system volume")
                mutation_replies.append("I've unmuted the system volume.")
            elif act == "up":
                actions.append("Increased system volume")
                mutation_replies.append("I've increased the system volume for you.")
            elif act == "down":
                actions.append("Decreased system volume")
                mutation_replies.append("I've decreased the system volume for you.")
            else:
                actions.append(f"Adjusted system volume ({act})")
                mutation_replies.append("I've adjusted the system volume for you.")
        elif tool_name == "screen_brightness":
            val = tool_args.get("value")
            if val is not None:
                actions.append(f"Set brightness to {val}%")
                mutation_replies.append(f"I've set the screen brightness to {val}%.")
            else:
                actions.append("Adjusted screen brightness")
                mutation_replies.append("I've adjusted the screen brightness for you.")
        elif tool_name == "lock_workstation":
            actions.append("Locked Windows desktop")
            mutation_replies.append("I've locked your workstation.")
        elif tool_name == "system_power":
            p_act = str(tool_args.get("action", "power")).strip().lower()
            actions.append(f"Executed system power: {p_act}")
            mutation_replies.append(tool_result)
        elif tool_name == "whatsapp_send_message":
            recipient = str(tool_args.get("recipient", "contact")).strip()
            act_log, reply_msg = _format_whatsapp_success_or_error(recipient, tool_result)
            actions.append(act_log)
            mutation_replies.append(reply_msg)
        elif tool_name == "whatsapp_save_contact":
            name = str(tool_args.get("name", "Contact")).strip()
            actions.append(f"Saved {name.title()}'s contact on WhatsApp")
            mutation_replies.append(f"I've saved {name.title()}'s contact on WhatsApp.")
        elif tool_name == "robot_stunt":
            stunt = str(tool_args.get("stunt", "stunt")).strip()
            actions.append(f"Executed robot stunt: {stunt.title()}")
            mutation_replies.append(f"I've executed the {stunt.title()} stunt on Rufus.")
        elif tool_name == "save_user_memory":
            title = str(tool_args.get("title", "Fact")).strip()
            cat = str(tool_args.get("category", "General")).strip().title()
            actions.append(f"Remembered: {title}")
            mutation_replies.append(f"I've saved that to memory under {cat}: '{title}'.")
        elif tool_name in OBSERVATION_TOOLS or tool_name in {"capture_screenshot", "inspect_screen", "web_search", "spotify_get_current_track", "whatsapp_get_last_interaction", "whatsapp_search_contacts", "whatsapp_list_messages", "whatsapp_list_chats", "whatsapp_get_message_context"}:
            has_observation_tool = True
            if tool_name in {"capture_screenshot", "inspect_screen"}:
                actions.append("Inspected screen with Vision AI")
            elif tool_name == "web_search":
                query = str(tool_args.get("query", "")).strip()
                actions.append(f"Searched web for '{query}'" if query else "Searched web")
            elif tool_name == "spotify_get_current_track":
                actions.append("Checked currently playing Spotify track")
            elif tool_name == "spotify_library":
                lib_act = str(tool_args.get("action", "library")).replace("_", " ")
                actions.append(f"Spotify library: {lib_act}")
            elif tool_name == "timer_status":
                actions.append("Checked active focus timer status")
            elif tool_name == "task_list":
                actions.append("Checked tasks & reminders")
            elif tool_name == "calendar_list":
                actions.append("Checked calendar schedule")
            elif tool_name == "get_weather":
                loc = str(tool_args.get("location") or "").strip()
                actions.append(f"Checked weather for {loc}" if loc else "Checked local weather")
            elif tool_name == "whatsapp_get_last_interaction":
                contact = str(tool_args.get("contact", "contact")).strip()
                actions.append(f"Read {contact.title()}'s reply on WhatsApp")
            elif tool_name == "whatsapp_search_contacts":
                query = str(tool_args.get("query", "")).strip()
                actions.append(f"Searched WhatsApp contacts for {query.title()}" if query else "Searched WhatsApp contacts")
            elif tool_name == "whatsapp_list_messages":
                actions.append("Checked recent messages on WhatsApp")
            elif tool_name == "whatsapp_list_chats":
                actions.append("Listed recent WhatsApp chats")
            elif tool_name == "whatsapp_get_message_context":
                actions.append("Read WhatsApp message context")
            elif tool_name == "identify_person_on_camera":
                if tool_result.startswith("Blocked:"):
                    actions.append("Blocked: Camera Vision (requires Island or Robot mode)")
                else:
                    actions.append("Scanned webcam for identity & mood")
            elif tool_name == "lookup_person_memory":
                target_person = str(tool_args.get("person_name") or "").strip()
                actions.append(
                    f"Looked up memory for {target_person}"
                    if target_person
                    else "Looked up person memory"
                )
        else:
            clean_name = tool_name.replace("_", " ").title()
            actions.append(f"Executed {clean_name}")
            mutation_replies.append(f"I've completed {clean_name} for you.")

        # Prepare observation message for LLM synthesis (used if tool is an observation tool)
        persona = state.get("persona", "companion")
        if tool_name == "web_search":
            if persona == "researcher":
                instruction = (
                    "Synthesize these search findings into an objective, structured research summary. "
                    "Cite verified facts with inline Markdown hyperlinks formatted as [Source Name](URL) using the provided results. "
                    "Highlight verified dates, technical specifications, and key conclusions."
                )
            elif persona == "instructor":
                instruction = (
                    "Synthesize these search findings thoroughly for the student. Break down core concepts, "
                    "cite reference links as Markdown [Source Name](URL), and conclude with a Socratic reflection question."
                )
            elif persona == "coder":
                instruction = (
                    "Extract the verified technical facts, API specs, or documentation links from these results. "
                    "Provide a concise, code-centric answer with production snippets and source links."
                )
            else:
                instruction = (
                    "In 1 to 3 informative sentences, answer the user's question directly based on these live search findings. "
                    "Include the primary reference link as a Markdown hyperlink [Source](URL)."
                )
        elif persona == "instructor":
            instruction = (
                "Synthesize these findings thoroughly for the student. Break down core principles, "
                "provide conceptual depth and clear explanations, and conclude with a Socratic check question."
            )
        elif persona == "researcher":
            instruction = (
                "Synthesize these findings into an objective, evidence-driven technical summary with citations and key facts."
            )
        elif persona == "coder":
            instruction = (
                "Provide a concise, code-centric answer with production-ready snippets and edge case analysis."
            )
        else:
            instruction = (
                "In 1 to 2 short, voice-friendly sentences, describe the findings and directly answer the user's question."
            )

        current_messages.append({
            "role": "user",
            "content": f"[Tool observation from {tool_name}]: {tool_result}\n{instruction}",
        })

    # Short-circuit: If all executed tools were mutation actions, skip LLM Call 2 entirely!
    force_call2 = os.environ.get("RUFUS_FORCE_CALL2", "0") == "1"
    if not has_observation_tool and mutation_replies and not force_call2:
        instant_reply = " ".join(mutation_replies)
        _persist_turn_memory(
            session_id=session_id,
            user_text=state["message"],
            assistant_reply=instant_reply,
            actions=actions,
            model_used=state.get("model_used") or "fast_action",
            confidence=state.get("confidence"),
        )
        return {
            **state,
            "reply": instant_reply,
            "tool_calls": [],
            "actions": actions,
            "messages": current_messages,
            "skip_respond": True,
            "authorization": pending_auth,
        }

    return {
        **state,
        "tool_calls": [],
        "actions": actions,
        "messages": current_messages,
        "skip_respond": False,
    }


async def respond_node(state: AgentState) -> AgentState:
    """Synthesize final voice-friendly reply following tool execution (tools=None to guarantee no loops)."""
    session_id = state["session_id"]
    current_messages = list(state.get("messages", []))

    # Ask model to speak natural-language confirmation based on tool observation
    completion = await get_completion(current_messages, tools=None)
    reply = sanitize_reply(str(completion))
    if not reply:
        persona = state.get("persona", "companion")
        last_action = state.get("actions", ["your request"])[-1] if state.get("actions") else "your request"
        if persona in {"instructor", "researcher", "coder"}:
            # Find the last tool observation to avoid robotic companion fallback
            last_obs = ""
            for m in reversed(current_messages):
                if m.get("role") == "user" and "[Tool observation from" in m.get("content", ""):
                    last_obs = m["content"]
                    break
            if last_obs and "]: " in last_obs:
                obs_body = last_obs.split("]: ", 1)[-1].split("\n")[0]
                reply = f"Regarding {last_action}:\n\n{obs_body}"
            else:
                reply = f"I've completed {last_action}."
        else:
            reply = f"I've completed {last_action} for you."

    model_used = getattr(completion, "model_used", state.get("model_used", "ollama"))

    # Save completed turn into persistent conversation memory
    conversation_memory.add_message(session_id, "user", state["message"])
    conversation_memory.add_message(session_id, "assistant", reply)
    conf_val = state.get("confidence")
    acc_str = f"{conf_val * 100:.1f}%" if conf_val is not None else None
    hybrid_memory.save_turn(
        session_id=session_id,
        user_text=state["message"],
        assistant_reply=reply,
        actions=state.get("actions", []),
        model_used=model_used,
        accuracy=acc_str,
    )

    return {
        **state,
        "reply": reply,
        "model_used": model_used,
        "tool_calls": [],
    }


def route_after_tools(state: AgentState) -> str:
    """
    Conditional edge determining if execution can finish immediately (mutation action)
    or must continue to respond_node for LLM observation synthesis (search/vision).
    """
    if state.get("skip_respond"):
        return END
    return "respond"


def _build_graph():
    graph = StateGraph(AgentState)
    graph.add_node("router", router_node)
    graph.add_node("chat", chat_node)
    graph.add_node("agent", agent_node)
    graph.add_node("tools", tools_node)
    graph.add_node("respond", respond_node)

    # 1. Entry Point: System 1 Decision Router (Laya)
    graph.set_entry_point("router")

    # 2. Branching: Pure speech skips tools; action requests deliberate with tools
    graph.add_conditional_edges(
        "router",
        route_after_router,
        {"chat": "chat", "agent": "agent"},
    )

    # 3. Speech Path: Directly concludes to END (zero tool hallucination)
    graph.add_edge("chat", END)

    # 4. Action Path: Executes tools if emitted; otherwise finishes to END
    graph.add_conditional_edges(
        "agent",
        should_call_tools,
        {"tools": "tools", END: END},
    )

    # 5. Tool Path: Mutation actions short-circuit directly to END; observation tools synthesize in respond_node
    graph.add_conditional_edges(
        "tools",
        route_after_tools,
        {"respond": "respond", END: END},
    )
    graph.add_edge("respond", END)

    return graph.compile()


agent_graph = _build_graph()


async def _auto_extract_memory_background(user_msg: str, assistant_reply: str) -> None:
    """Asynchronous background worker that distills persistent project updates or preferences into SQLite."""
    text = (user_msg or "").strip()
    if not text or len(text.split()) < 3:
        return

    lower = text.lower()
    trigger_words = {
        "project", "building", "working on", "built", "implemented",
        "my name is", "i am", "prefer", "remember", "sister", "brother",
        "mother", "father", "friend", "contact", "gpio", "hardware", "routine",
    }
    if not any(w in lower for w in trigger_words):
        return

    try:
        extract_prompt = [
            {
                "role": "system",
                "content": (
                    "You are Rufus's quiet memory assistant. Extract long-term user identity facts, active project status, "
                    "or personal preferences from this conversation turn. Return ONLY a JSON list of objects:\n"
                    '[{"category": "project"|"preference"|"relationship"|"general", "title": "short handle", "content": "dense fact"}]\n'
                    "If nothing worth remembering long-term, return: []"
                ),
            },
            {
                "role": "user",
                "content": f"User: {text}\nAssistant: {assistant_reply[:300]}",
            },
        ]
        completion = await get_completion(extract_prompt, tools=None)
        raw_res = str(completion).strip()
        # Parse JSON block
        if "[" in raw_res and "]" in raw_res:
            json_str = raw_res[raw_res.find("[") : raw_res.rfind("]") + 1]
            items = json.loads(json_str)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and item.get("title") and item.get("content"):
                        hybrid_memory.save_user_memory(
                            category=item.get("category", "general"),
                            title=item["title"],
                            content=item["content"],
                        )
                        logger.info("Auto-saved background memory: [%s] %s", item.get("category"), item["title"])
    except Exception as exc:
        logger.debug("Background memory extraction skipped: %s", exc)


async def _execute_cancel_pending(
    session_id: str,
    pending: dict[str, Any],
    message: str,
    persona: str,
) -> AgentState:
    tool_name = pending["tool_name"]
    hybrid_memory.clear_pending_action(session_id)
    reply = "Cancelled. I won't proceed with that action."
    actions = [f"Cancelled {tool_name.replace('_', ' ').title()}"]
    _persist_turn_memory(
        session_id=session_id,
        user_text=f"{message} (cancelled pending {tool_name})",
        assistant_reply=reply,
        actions=actions,
        model_used="pending_action_gate",
        confidence=1.0,
    )
    return {
        "session_id": session_id,
        "message": message,
        "persona": persona,
        "reply": reply,
        "model_used": "pending_action_gate",
        "action_type": "action",
        "confidence": 1.0,
        "actions": actions,
        "tool_calls": [],
        "messages": [],
        "authorization": None,
    }


async def _execute_confirmed_pending(
    session_id: str,
    pending: dict[str, Any],
    message: str,
    persona: str,
    edited_text: str | None = None,
) -> AgentState:
    tool_name = pending["tool_name"]
    args = dict(pending["arguments"])
    candidates = pending.get("candidates", [])
    if edited_text is not None and edited_text.strip() and tool_name == "whatsapp_send_message":
        args["message"] = edited_text.strip()

    hybrid_memory.clear_pending_action(session_id)
    tool_result = await _dispatch_tool(tool_name, args)

    if tool_name == "whatsapp_send_message":
        disp_name = candidates[0]["name"] if candidates else str(args.get("recipient", "contact"))
        act_log, reply = _format_whatsapp_success_or_error(disp_name, tool_result)
    elif tool_name == "lock_workstation":
        if tool_result.startswith("Blocked:"):
            act_log = "Blocked: Lock Workstation"
            reply = tool_result.replace("Blocked:", "").strip()
        else:
            act_log = "Locked Windows desktop"
            reply = "I've locked your workstation."
        disp_name = "workstation"
    else:
        clean_name = tool_name.replace("_", " ").title()
        act_log = f"Executed {clean_name}"
        reply = tool_result
        disp_name = clean_name

    actions = [act_log]
    _persist_turn_memory(
        session_id=session_id,
        user_text=f"{message} (confirmed {tool_name} -> {disp_name})",
        assistant_reply=reply,
        actions=actions,
        model_used="pending_action_gate",
        confidence=1.0,
    )
    return {
        "session_id": session_id,
        "message": message,
        "persona": persona,
        "reply": reply,
        "model_used": "pending_action_gate",
        "action_type": "action",
        "confidence": 1.0,
        "actions": actions,
        "tool_calls": [],
        "messages": [],
        "authorization": None,
    }


def _resolve_session_llm(
    session_id: str,
    provider: str | None = None,
    model_id: str | None = None,
) -> tuple[str | None, str | None]:
    eff_provider = (provider or "").strip() or None
    eff_model = (model_id or "").strip() or None
    if not eff_model:
        saved = hybrid_memory.get_session_model(session_id)
        if saved.get("model_id"):
            eff_model = saved["model_id"]
            eff_provider = eff_provider or saved.get("provider") or None
    return eff_provider, eff_model


async def resolve_pending_approval(
    session_id: str,
    decision: str,
    edited_text: str | None = None,
    persona: str = "companion",
    model_id: str | None = None,
    provider: str | None = None,
) -> AgentState:
    """Resolve an active pending action explicitly via UI SecurityApprovalBox decision."""
    pending = hybrid_memory.get_pending_action(session_id)
    if not pending:
        return {
            "session_id": session_id,
            "message": decision,
            "persona": persona,
            "reply": "That authorization request has already expired or been resolved.",
            "model_used": "pending_action_gate",
            "action_type": "action",
            "confidence": 1.0,
            "actions": [],
            "tool_calls": [],
            "messages": [],
            "authorization": None,
        }

    eff_provider, eff_model = _resolve_session_llm(session_id, provider, model_id)
    with use_llm_selection(provider=eff_provider, model_id=eff_model):
        if decision == "approved":
            return await _execute_confirmed_pending(
                session_id=session_id,
                pending=pending,
                message="Approved via authorization prompt",
                persona=persona,
                edited_text=edited_text,
            )
        return await _execute_cancel_pending(
            session_id=session_id,
            pending=pending,
            message="Denied via authorization prompt",
            persona=persona,
        )


async def _handle_pending_action(session_id: str, message: str, persona: str) -> AgentState | None:
    """
    Resolve active multi-turn confirmation or contact-selection replies deterministically
    BEFORE Laya runs, preventing 'Yes'/'1'/'Ansh 855' from falling into chat_node.
    Returns None if no active pending action applies (stale pending actions are cleared).
    """
    pending = hybrid_memory.get_pending_action(session_id)
    if not pending:
        return None

    tool_name = pending["tool_name"]
    args = dict(pending["arguments"])
    stage = pending["stage"]
    candidates = pending.get("candidates", [])

    if _is_cancel_reply(message):
        return await _execute_cancel_pending(session_id, pending, message, persona)

    if stage == "awaiting_selection":
        chosen = _resolve_selection_reply(message, candidates)
        if chosen is None:
            # Unrelated follow-up: discard stale pending selection and continue normally
            hybrid_memory.clear_pending_action(session_id)
            return None

        updated_args = {**args, "recipient": chosen["phone"]}
        msg_body = str(updated_args.get("message", "")).strip()
        hybrid_memory.save_pending_action(
            session_id=session_id,
            tool_name=tool_name,
            arguments=updated_args,
            stage="awaiting_confirmation",
            candidates=[chosen],
        )
        auth_payload = build_authorization_payload(
            session_id=session_id,
            tool_name=tool_name,
            arguments=updated_args,
            candidates=[chosen],
            expires_in_seconds=300,
        )
        reply = f"Got it — {chosen['name']} ({chosen['phone']}). Ready to send: '{msg_body}'. Please authorize below."
        actions = [f"Selected {chosen['name']} for WhatsApp"]
        _persist_turn_memory(
            session_id=session_id,
            user_text=f"{message} (selected {chosen['name']} for {tool_name})",
            assistant_reply=reply,
            actions=actions,
            model_used="pending_action_gate",
            confidence=1.0,
        )
        return {
            "session_id": session_id,
            "message": message,
            "persona": persona,
            "reply": reply,
            "model_used": "pending_action_gate",
            "action_type": "action",
            "confidence": 1.0,
            "actions": actions,
            "tool_calls": [],
            "messages": [],
            "authorization": auth_payload,
        }

    if stage == "awaiting_confirmation" and _is_confirm_reply(message):
        return await _execute_confirmed_pending(session_id, pending, message, persona)

    # Unrelated follow-up while waiting for confirmation -> clear stale state and proceed normally
    hybrid_memory.clear_pending_action(session_id)
    return None


async def run_agent(
    session_id: str,
    message: str,
    persona: str = "companion",
    model_id: str | None = None,
    provider: str | None = None,
    client_mode: str = "desktop",
) -> AgentState:
    eff_provider, eff_model = _resolve_session_llm(session_id, provider, model_id)
    with use_llm_selection(provider=eff_provider, model_id=eff_model), use_client_mode(client_mode):
        handled = await _handle_pending_action(session_id, message, persona)
        if handled is not None:
            return handled

        state = await agent_graph.ainvoke(
            {
                "session_id": session_id,
                "message": message,
                "persona": persona,
                "reply": "",
                "model_used": "",
                "action_type": "",
                "confidence": 0.95,
                "actions": [],
                "tool_calls": [],
                "messages": [],
            }
        )
        # Fire asynchronous background memory extraction (zero latency added to turn)
        asyncio.create_task(_auto_extract_memory_background(message, state.get("reply", "")))
        return state
