"""
Laya-based System 1 Decision Router for Rufus Agent Core.

Uses Convai Innovations' Laya (ModernBERT-large decision model) to classify
incoming user utterances in a single forward pass without generating text.

Differentiates:
- 'speech': Conversational queries, greetings, general questions, chitchat.
  Routes to chat_node (LLM with tools=None) to eliminate tool hallucinations
  and optimize voice latency.
- 'action': OS application launches, WhatsApp messaging, Spotify/volume controls,
  vision screen inspections, robot physical stunts, timers.
  Routes to agent_node (LLM with tools=TOOL_DEFINITIONS).
"""
import logging
import os
import re
from pathlib import Path
from typing import Literal, TypedDict

from app.config import BASE_DIR, get_settings

logger = logging.getLogger(__name__)

ActionType = Literal["speech", "action"]
PersonaIntent = Literal["companion", "instructor", "researcher", "coder"]


class ClassificationResult(TypedDict):
    action_type: ActionType
    persona_intent: PersonaIntent
    confidence: float
    source: str
    reason: str


# Global singleton for the Laya Router instance
_laya_router = None
_laya_init_failed = False


def _build_laya_router():
    """Initialize Laya Router from local models/laya directory (offline, zero Hub downloads)."""
    from laya import Router

    settings = get_settings()
    local_dir = Path(settings.laya_model_path)
    if not local_dir.is_absolute():
        local_dir = BASE_DIR / local_dir

    device = settings.laya_device or "cpu"
    if (local_dir / "rl_agent_config.json").exists():
        models_map = {"english": str(local_dir)}
        multi_dir = local_dir / "multilingual"
        if (multi_dir / "rl_agent_config.json").exists():
            models_map["multilingual"] = str(multi_dir)

        logger.info("Loading local Laya router from %s (device=%s)", local_dir, device)
        router = Router(
            models=models_map,
            default="english",
            max_loaded=1,
            device=device,
            preload=False,
            vega=False,
        )
        router.preload(["english"])
        return router

    # Fallback: use existing HF cache offline without re-downloading
    os.environ.setdefault("HF_HUB_OFFLINE", "1")
    logger.info("Local Laya dir not found at %s; loading offline HF cache (device=%s)", local_dir, device)
    return Router(default="english", max_loaded=1, device=device, preload=False, vega=False)


def preload_laya_router() -> bool:
    """Pre-warm local Laya checkpoint during FastAPI lifespan startup."""
    global _laya_router, _laya_init_failed
    if _laya_init_failed:
        return False
    if _laya_router is not None:
        return True
    try:
        _laya_router = _build_laya_router()
        return True
    except ImportError:
        _laya_init_failed = True
        logger.info("Laya package not installed; using resilient heuristic router.")
        return False
    except Exception as exc:
        logger.warning("Failed to preload Laya router: %s", exc)
        return False

DECISION_QUESTIONS = {
    "action_type": {
        "type": "choice",
        "instructions": (
            "Determine whether the user is asking Rufus to execute an external OS/hardware action or engage in conversational speech."
        ),
        "criteria": {
            "speech": (
                "Conversational dialogue, greetings, asking how Rufus is feeling, asking to tell a joke or story, "
                "answering general knowledge questions, giving advice, pedagogical explanations, conceptual questions, "
                "or verbal explanations without executing software."
            ),
            "action": (
                "Requests to open or close desktop applications, launch software, send a WhatsApp message, "
                "check recent WhatsApp chats, messages, or replies, control Spotify or system volume, "
                "lock, shut down, restart, or sleep the computer, inspect the computer screen with vision, "
                "or trigger robot motor stunts."
            ),
        },
    },
    "persona_intent": {
        "type": "choice",
        "instructions": (
            "Determine the pedagogical, analytical, or stylistic persona best suited to address the user's utterance."
        ),
        "criteria": {
            "companion": (
                "Short everyday dialogue, greetings, casual banter, quick confirmations, desktop actions, or brief voice assistant queries."
            ),
            "instructor": (
                "In-depth conceptual explanations, 'explain what is', academic or scientific inquiries, learning how a mechanism works, or asking for teaching and analogies."
            ),
            "researcher": (
                "Technical literature reviews, comparative benchmarks, multi-perspective investigations, trade-off evaluations, citations, or empirical data synthesis."
            ),
            "coder": (
                "Programming questions, software architecture, debugging code, writing scripts, regex, data structures, algorithms, or API implementations."
            ),
        },
    },
}

# Fast regex patterns for resilient fallback and semantic validation
ACTION_PATTERNS = [
    # OS & App launches (exclude 'open source', 'open question')
    r"\b(?:open|launch|start|run|close)\b.*?\b(?:app|chrome|browser|vscode|code|whatsapp|spotify|explorer|terminal|antigravity|notepad|calculator|calc)\b",
    r"\b(?:open|launch|start)\s+(?!source\b|question\b|world\b|mind\b)[a-z0-9_\-\.]+",
    # WhatsApp messaging & reply checks
    r"\b(?:send|whatsapp|text|message)\b.*?\b(?:to|saying|that)\b",
    r"\b(?:what\s+did\s+\w+(?:\s+\w+)?\s+(?:reply|say|text|message|send)|(?:did|has|have)\s+\w+(?:\s+\w+)?\s+repl(?:y|ied))\b",
    r"\b(?:any\s+(?:reply|replies|response|messages?)\s+from|check\s+(?:my\s+)?(?:whatsapp|chats?|messages?|replies)|recent\s+(?:whatsapp\s+)?chats?|list\s+(?:my\s+)?chats?)\b",
    r"\b(?:check\s+whatsapp|whatsapp\s+message)\b",
    # Media & system controls (avoid bare 'spotify' in conversational context)
    r"\b(?:play|pause|resume|skip|mute|unmute)\b",
    r"\b(?:next\s+(?:song|track)|previous\s+(?:song|track)|what\s+song\s+is\s+playing|currently\s+playing\s+on\s+spotify)\b",
    r"\b(?:what(?:'s|\s+is)|which)\s+(?:the\s+)?(?:current\s+)?(?:song|track|music)\s+(?:is\s+)?(?:playing|running|on)(?:\s+on\s+spotify)?\b",
    r"\b(?:current(?:ly)?\s+(?:playing|running)\s+(?:song|track|music)|music\s+(?:playing|running)\s+on\s+spotify)\b",
    r"\b(?:my\s+)?(?:spotify\s+)?(?:playlists?|liked\s+songs|top\s+tracks|recently\s+played)\b|\blike\s+this\s+(?:song|track)\b|\badd\s+(?:this\s+|current\s+)?(?:song|track)\s+to\b",
    r"\b(?:spotify|volume|brightness|sound|audio)\s+(?:up|down|to|\d+|track|song|playlist|music|percent|higher|lower|a\s+bit|thoda|thodi)",
    r"\b(?:turn\s+(?:up|down)|set\s+(?:volume|brightness)|mute\s+(?:sound|system|volume)|silence\s+(?:the\s+)?(?:master\s+)?volume|restore\s+(?:sound|audio|volume))",
    r"\b(?:increase|decrease|lower|raise)\s+(?:the\s+)?(?:volume|sound|audio|brightness)\b",
    # Live Weather & Search
    r"\b(?:weather|forecast|temperature|humidity|rainfall|mausam)\b",
    r"\b(?:search\s+(?:the\s+web|online|google|internet)|look\s+up|find\s+online)\b",
    r"\b(?:search\s+(?:online|the\s+web|google)\s+for|look\s+up)\b.*?\b(?:weather|forecast|temperature|stock|price|news|score|rates?|gold|release)\b",
    # Vision & Screen inspection
    r"\b(?:inspect|take\s+a\s+screenshot|capture\s+(?:the\s+)?screen|what'?s\s+on\s+(?:my\s+)?screen|look\s+at\s+(?:my\s+)?screen|read\s+(?:the\s+)?(?:screen|monitor|display|terminal))\b",
    # Camera face & emotion recognition
    r"\b(?:who(?:'s|\s+is)\s+(?:on\s+(?:the\s+)?camera|in\s+front\s+of\s+(?:the\s+)?(?:camera|me|you)|using\s+(?:the\s+)?laptop|sitting\s+here|looking\s+at\s+you)|check\s+(?:the\s+)?(?:camera|webcam)|(?:detect|check|read)\s+(?:my\s+|their\s+)?(?:face|emotion|mood)|who\s+do\s+you\s+see)\b",
    # Enrolled person memory follow-ups
    r"\b(?:tell\s+me\s+about\s+(?:him|her|them|this\s+person)|who\s+is\s+(?:he|she|this\s+guy|this\s+person))\b",
    # Physical stunts / Robot movements
    r"\b(?:sit|stand|wag|backflip|dance|walk|bark|stunt|move)\b",
    # Productivity, Timers & Tasks
    r"\b(?:set|start|pause|resume|stop|cancel|reset|check|add\s+\d+\s+(?:min|mins|minutes|sec|secs|seconds)(?:\s+to)?)\b.*?\b(?:timer|pomodoro|countdown)\b",
    r"\b(?:how\s+much\s+time\s+(?:is\s+)?left|timer\s+status|focus\s+mode|pomodoro)\b",
    r"\b(?:what(?:'s|\s+is)\s+(?:the\s+)?(?:current\s+)?time|current\s+time|tell\s+(?:me\s+)?(?:the\s+)?time|what\s+time\s+is\s+it|what(?:'s|\s+is)\s+today(?:'s)?\s+date|what\s+day\s+is\s+(?:it|today)|time\s+kya\s+hua)\b",
    r"\b(?:remind\s+me(?:\s+to)?|add\s+(?:a\s+)?(?:task|reminder|todo)|create\s+(?:a\s+)?(?:task|reminder)|mark\s+.*?\s+(?:done|complete|completed)|complete\s+(?:the\s+)?task|delete\s+(?:the\s+)?(?:task|reminder))\b",
    r"\b(?:show|list|check|what\s+are)\s+(?:my\s+)?(?:tasks?|reminders?|todos?|to-dos?|overdue\s+tasks?)\b",
    r"\b(?:schedule|add|book|create|update|move|reschedule|delete|cancel)\s+(?:a\s+|an\s+|the\s+)?(?:meeting|event|appointment|calendar)\b",
    r"\b(?:what(?:'s|\s+is)\s+on\s+my\s+(?:calendar|schedule|agenda)|check\s+(?:my\s+)?calendar|am\s+i\s+free|my\s+schedule\s+(?:today|tomorrow|this\s+week))\b",
    # System locks & power actions (shutdown / restart / sleep)
    r"\b(?:lock\s+(?:my\s+)?(?:pc|computer|laptop|workstation|screen))\b",
    r"\b(?:shut\s*down|shutdown|restart|reboot|hibernate|power\s+off)\b",
    r"\b(?:put\s+(?:my\s+|the\s+)?(?:laptop|pc|computer|system)\s+to\s+sleep|sleep\s+(?:my\s+|the\s+)?(?:laptop|pc|computer|system))\b",
    # Hinglish operational commands
    r"\b(?:aawaz|sound)\s+(?:thodi\s+)?(?:kam|badha|badhao|chup|dheemi)\b",
    r"\b(?:gaane\s+ki\s+aawaz|speaker\s+ki\s+aawaz)\b.*?\b(?:kam|badha|badhao|dheemi)\b",
    r"\b(?:notepad|calculator|calc|whatsapp|chrome|browser)\s+(?:khol|kholo|chalao|band\s+kar)\b",
    r"\b(?:khol|kholo|chalao|band\s+karo?)\s+(?:do\s+)?.*?\b(?:notepad|calculator|calc|whatsapp|chrome|browser)\b",
    r"\b(?:screen|display)\s+(?:dekh|dekho|check\s+karo?)\b",
    r"\b(?:search\s+karo?|online\s+search\s+karo?|mausam\s+kaisa\s+hai)\b",
]

SPEECH_PATTERNS = [
    r"^(?:hi|hello|hey|good\s+(?:morning|afternoon|evening)|howdy)\b",
    r"\b(?:how\s+are\s+you|who\s+are\s+you|what\s+is\s+your\s+name|tell\s+me\s+about\s+yourself)\b",
    r"\b(?:tell\s+me\s+a\s+joke|what\s+do\s+you\s+think\s+about|can\s+we\s+talk)\b",
    r"^(?:what\s+is|who\s+is|why\s+is|how\s+does|how\s+do|explain|define|tell\s+me\s+what)\s+(?!my\s+screen|on\s+(?:the\s+)?camera|in\s+front\s+of|using\s+(?:the\s+)?laptop|(?:the\s+)?(?:current\s+)?time|today(?:'s)?\s+date)",
]

# Patterns specifically identifying pure conceptual / educational requests
CONCEPTUAL_PATTERNS = [
    r"^(?:explain|teach\s+me|what\s+is|what\s+are|how\s+does|how\s+do|why\s+is|why\s+are|define|describe|clarify|elaborate)\b",
    r"\b(?:photosynthesis|quantum|physics|biology|chemistry|history|philosophy|calculus|mathematics|gravity|evolution)\b",
    r"\b(?:concept|theory|principle|fundamentals?|mental\s+model|analogy|how\s+it\s+works)\b",
]

CODER_PATTERNS = [
    r"^(?:can\s+you\s+)?(?:give\s+me\s+code|write|implement|create|generate|refactor|debug|fix)\b",
    r"\b(?:give\s+me\s+code|sample\s+code|example\s+code|code\s+snippet|source\s+code|print\s*[\(\"'])\b",
    r"\b(?:python|rust|c\+\+|cpp|typescript|javascript|golang|java|html|css|sql|bash|powershell|regex)\b.*?\b(?:code|function|script|algorithm|query|class|program|method|struct|loop)\b",
    r"\b(?:code|function|class|method|async|await|struct|enum|trait|decorator|pointer|refactor|debug|traceback|syntax|compiler)\b",
    r"```|[{}<>;=]{2,}",
]

RESEARCHER_PATTERNS = [
    r"^(?:compare|synthesize|analyze|contrast)\b",
    r"\b(?:research|benchmark|benchmarks|trade-offs?|literature|state\s+of\s+the\s+art|sota)\b",
    r"\b(?:empirical|dataset|metrics|latency\s+vs\s+throughput|pros\s+and\s+cons|whitepaper|rfc|deep\s+dive)\b",
]


def detect_persona_heuristic(cleaned: str) -> PersonaIntent:
    """Classify the user utterance into a persona style using the 5-tier Priority Cascade."""
    if any(re.search(p, cleaned) for p in CODER_PATTERNS):
        return "coder"
    if any(re.search(p, cleaned) for p in RESEARCHER_PATTERNS):
        return "researcher"
    if any(re.search(p, cleaned) for p in CONCEPTUAL_PATTERNS):
        return "instructor"
    return "companion"


def _has_enrolled_person_query(cleaned: str) -> bool:
    """Promote 'tell me about <name>' / 'who is <name>' to action when <name> matches an enrolled face."""
    if not any(
        cue in cleaned
        for cue in ("tell me about", "who is", "what do you know about", "remember about", "about ")
    ):
        return False
    try:
        from app.agent.hybrid_memory import hybrid_memory

        for face in hybrid_memory.list_known_faces(include_blobs=False):
            fname = str(face.get("name") or "").strip().lower()
            if fname and re.search(rf"\b{re.escape(fname)}\b", cleaned):
                return True
    except Exception:
        return False
    return False


def classify_with_fallback(text: str) -> ClassificationResult:
    """Heuristic 5-Tier Priority Cascade when Laya is not installed or loading."""
    cleaned = text.strip().lower()

    has_action_verb = any(re.search(p, cleaned) for p in ACTION_PATTERNS) or _has_enrolled_person_query(cleaned)
    is_coding = any(re.search(p, cleaned) for p in CODER_PATTERNS)
    is_research = any(re.search(p, cleaned) for p in RESEARCHER_PATTERNS)
    is_conceptual = any(re.search(p, cleaned) for p in CONCEPTUAL_PATTERNS)

    # PRIORITY 1: Physical OS / Hardware Actions
    if has_action_verb:
        action_persona = "coder" if is_coding and "screen" in cleaned else "companion"
        return {
            "action_type": "action",
            "persona_intent": action_persona,
            "confidence": 0.95,
            "source": "cascade_priority_1_action",
            "reason": "Matched physical/OS hardware action trigger",
        }

    # PRIORITY 2: Code Artifacts & Programming (write, implement, debug, code snippets)
    if is_coding:
        return {
            "action_type": "speech",
            "persona_intent": "coder",
            "confidence": 0.95,
            "source": "cascade_priority_2_coder",
            "reason": "Matched coding/implementation request",
        }

    # PRIORITY 3: Comparative Research / Benchmarks / Literature Synthesis
    if is_research:
        return {
            "action_type": "speech",
            "persona_intent": "researcher",
            "confidence": 0.95,
            "source": "cascade_priority_3_researcher",
            "reason": "Matched comparative research/benchmark request",
        }

    # PRIORITY 4: Conceptual Learning / Pedagogy / First Principles
    if is_conceptual:
        return {
            "action_type": "speech",
            "persona_intent": "instructor",
            "confidence": 0.95,
            "source": "cascade_priority_4_instructor",
            "reason": "Matched foundational concept/pedagogy request",
        }

    # PRIORITY 5: Conversational Dialogue / Greetings / Banter
    return {
        "action_type": "speech",
        "persona_intent": "companion",
        "confidence": 0.90,
        "source": "cascade_priority_5_companion",
        "reason": "Defaulted to conversational companion dialogue",
    }


def classify_intent(text: str) -> ClassificationResult:
    """
    Classify user message into 'speech' vs 'action' AND persona tone
    using Laya's non-autoregressive decision model or heuristic fallback.
    """
    if not text or not text.strip():
        return {
            "action_type": "speech",
            "persona_intent": "companion",
            "confidence": 1.0,
            "source": "empty_input",
            "reason": "Empty text defaulted to speech",
        }

    cleaned = text.strip().lower()
    has_action_verb = any(re.search(p, cleaned) for p in ACTION_PATTERNS) or _has_enrolled_person_query(cleaned)
    is_conceptual = any(re.search(p, cleaned) for p in CONCEPTUAL_PATTERNS)

    global _laya_router, _laya_init_failed

    # Try Laya model
    if not _laya_init_failed:
        try:
            if _laya_router is None:
                logger.info("Initializing Laya System 1 Decision Router...")
                _laya_router = _build_laya_router()

            predictions = _laya_router.predict(text, DECISION_QUESTIONS)
            if predictions and isinstance(predictions, dict):
                answers = predictions.get("answers", {}) if isinstance(predictions.get("answers"), dict) else {}

                # 1. Parse Action Type Decision
                action_dec = answers.get("action_type") or predictions.get("action_type")
                action_choice = "speech"
                action_confidence = 0.85
                action_prob = 0.0

                if isinstance(action_dec, dict):
                    action_choice = action_dec.get("choice") or action_dec.get("value") or "speech"
                    scores = action_dec.get("probabilities", {})
                    action_confidence = float(action_dec.get("answer_confidence") or scores.get(action_choice, 0.85))
                    action_prob = float(scores.get("action", 0.0))

                # 2. Parse Persona Intent Decision
                persona_dec = answers.get("persona_intent") or predictions.get("persona_intent")
                persona_choice = detect_persona_heuristic(cleaned)
                if isinstance(persona_dec, dict):
                    candidate_persona = persona_dec.get("choice") or persona_dec.get("value")
                    if candidate_persona in {"companion", "instructor", "researcher", "coder"}:
                        persona_choice = candidate_persona

                is_coding = any(re.search(p, cleaned) for p in CODER_PATTERNS)
                is_research = any(re.search(p, cleaned) for p in RESEARCHER_PATTERNS)

                # Invariant 1: Physical OS/hardware actions default to companion persona unless specifically coding
                if action_choice == "action" and not is_coding:
                    persona_choice = "companion"

                # Invariant 2: Pure conceptual, coding, or research inquiries without explicit OS verbs
                # must ALWAYS stay on the speech path to prevent unneeded tool calling.
                if (is_conceptual or is_coding or is_research) and not has_action_verb:
                    logger.info("Pure knowledge/coding utterance detected; forcing speech path.")
                    return {
                        "action_type": "speech",
                        "persona_intent": persona_choice,
                        "confidence": max(action_confidence, 0.92),
                        "source": "laya_intent_guard",
                        "reason": f"Pure knowledge inquiry routed to speech ({persona_choice} mode)",
                    }

                # Tier 2 Action-Intent Gating & Logit Calibration
                # Case A: Laya predicted 'action', but utterance lacks any verified action verb or tool target.
                # Demote uncalibrated false-actions (e.g. "Hi Rufus!", "Tell me a joke") to speech.
                if action_choice == "action" and not has_action_verb:
                    logger.info("Laya predicted action without operational verb/target; Tier 2 demoting to speech path.")
                    speech_score = float(scores.get("speech", max(0.0, 1.0 - action_prob))) if isinstance(action_dec, dict) else action_confidence
                    return {
                        "action_type": "speech",
                        "persona_intent": "companion",
                        "confidence": round(speech_score, 4),
                        "source": "tier2_action_intent_gate",
                        "reason": "Utterance lacks verified operational verb or target entity",
                    }

                # Case B: Laya predicted 'speech', but utterance contains explicit operational command.
                # Promote to action path (e.g. "mute", "volume 65", "open calculator").
                if action_choice == "speech" and has_action_verb:
                    logger.info("Operational command detected in Tier 2 pre-check; promoting to action path.")
                    return {
                        "action_type": "action",
                        "persona_intent": persona_choice if is_coding else "companion",
                        "confidence": 0.95,
                        "source": "tier2_action_intent_gate",
                        "reason": "Matched verified operational action pattern",
                    }

                if action_choice in {"speech", "action"}:
                    return {
                        "action_type": action_choice,
                        "persona_intent": persona_choice,
                        "confidence": action_confidence,
                        "source": "laya",
                        "reason": f"Laya decision: {action_choice}/{persona_choice} ({action_confidence:.2f})",
                    }
        except ImportError:
            _laya_init_failed = True
            logger.info("Laya package not installed; using resilient heuristic router.")
        except Exception as exc:
            logger.warning("Laya inference encountered error: %s; falling back to heuristic.", exc)

    return classify_with_fallback(text)

