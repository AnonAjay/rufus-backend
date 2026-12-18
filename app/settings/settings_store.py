"""
Persistent Settings & Encrypted Provider Credential Store (`data/settings.db`).
Uses Windows DPAPI (`CryptProtectData` / `CryptUnprotectData`) to protect API keys at rest
under the current OS user identity; secrets are never returned unmasked over REST.
"""
import base64
import ctypes
from ctypes import wintypes
import json
import logging
import os
import sqlite3
import sys
import time
from typing import Any
from urllib import error as urlerror
from urllib import request as urlrequest
from uuid import uuid4

from app.config import BASE_DIR, get_settings

logger = logging.getLogger(__name__)

DB_PATH = BASE_DIR / "data" / "settings.db"

VALID_PROVIDERS = {"ollama", "gemini", "anthropic", "nebius", "groq", "custom"}
VALID_PERSONAS = {"auto", "companion", "instructor", "researcher", "coder"}
VALID_TTS_OUTPUT_TARGETS = {"auto", "robot_only", "laptop_only"}

DEFAULT_PROVIDERS: list[tuple[str, str, str]] = [
    ("ollama", "Ollama (Local)", ""),
    ("gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta"),
    ("anthropic", "Anthropic Claude", "https://api.anthropic.com/v1"),
    ("nebius", "Nebius Token Factory", "https://api.tokenfactory.nebius.ai/v1"),
    ("groq", "Groq Cloud", "https://api.groq.com/openai/v1"),
    ("custom", "OpenAI / Custom URL", "https://api.openai.com/v1"),
]

DEFAULT_MODELS: list[tuple[str, str, str, str, str, int]] = [
    ("m-ollama-llama32", "ollama", "llama3.2:latest", "Llama 3.2: latest", "3B", 1),
    ("m-ollama-moondream2", "ollama", "moondream2:latest", "Moondream 2: 1.8B", "Vision", 0),
    ("m-gemini-25flash", "gemini", "gemini-2.5-flash", "Gemini 2.5 Flash", "Free / Fast", 1),
    ("m-gemini-25pro", "gemini", "gemini-2.5-pro", "Gemini 2.5 Pro", "Reasoning", 1),
    ("m-anthropic-sonnet4", "anthropic", "claude-sonnet-4-20250514", "Claude Sonnet 4", "Sonnet", 1),
    ("m-anthropic-haiku35", "anthropic", "claude-3-5-haiku-latest", "Claude 3.5 Haiku", "Fast", 1),
    ("m-nebius-nemotron340", "nebius", "nvidia/nemotron-4-340b-instruct", "Nemotron-4 340B", "340B", 1),
    ("m-nebius-llama70", "nebius", "meta-llama/Meta-Llama-3.1-70B-Instruct", "Llama 3.1 70B", "70B", 1),
    ("m-groq-llama70", "groq", "llama-3.3-70b-versatile", "Llama 3.3 70B", "70B", 1),
    ("m-groq-llama8", "groq", "llama-3.1-8b-instant", "Llama 3.1 8B Instant", "8B", 1),
    ("m-custom-gpt4omini", "custom", "gpt-4o-mini", "GPT-4o mini", "OpenAI", 1),
]

PROVIDER_COLORS: dict[str, str] = {
    "ollama": "#00e5ff",
    "gemini": "#60a5fa",
    "anthropic": "#e07a5f",
    "nebius": "#818cf8",
    "groq": "#f59e0b",
    "custom": "#34d399",
}


# --- Windows DPAPI Secret Protection ---

class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_protect(plaintext: str) -> str:
    if not plaintext:
        return ""
    raw = plaintext.encode("utf-8")
    if sys.platform == "win32":
        try:
            in_buf = ctypes.create_string_buffer(raw, len(raw))
            in_blob = _DATA_BLOB(len(raw), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
            out_blob = _DATA_BLOB()
            if ctypes.windll.crypt32.CryptProtectData(
                ctypes.byref(in_blob), "RufusAPIKey", None, None, None, 0x01, ctypes.byref(out_blob)
            ):
                try:
                    encrypted = ctypes.string_at(out_blob.pbData, out_blob.cbData)
                    return "dpapi:" + base64.b64encode(encrypted).decode("ascii")
                finally:
                    ctypes.windll.kernel32.LocalFree(out_blob.pbData)
        except Exception as exc:
            logger.warning("DPAPI encryption fallback due to error: %s", exc)
    return "b64:" + base64.b64encode(raw).decode("ascii")


def _dpapi_unprotect(stored: str) -> str:
    if not stored:
        return ""
    if stored.startswith("dpapi:"):
        payload = base64.b64decode(stored[6:])
        if sys.platform == "win32":
            in_buf = ctypes.create_string_buffer(payload, len(payload))
            in_blob = _DATA_BLOB(len(payload), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
            out_blob = _DATA_BLOB()
            if ctypes.windll.crypt32.CryptUnprotectData(
                ctypes.byref(in_blob), None, None, None, None, 0x01, ctypes.byref(out_blob)
            ):
                try:
                    return ctypes.string_at(out_blob.pbData, out_blob.cbData).decode("utf-8")
                finally:
                    ctypes.windll.kernel32.LocalFree(out_blob.pbData)
        return ""
    if stored.startswith("b64:"):
        try:
            return base64.b64decode(stored[4:]).decode("utf-8")
        except Exception:
            return ""
    return stored


def mask_secret(raw: str) -> str:
    clean = (raw or "").strip()
    if not clean:
        return ""
    if len(clean) <= 6:
        return "••••"
    return f"••••{clean[-4:]}"


# --- SQLite Store ---

def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS provider_configs (
            provider_id TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            base_url TEXT NOT NULL DEFAULT '',
            encrypted_api_key TEXT NOT NULL DEFAULT '',
            updated_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS custom_models (
            id TEXT PRIMARY KEY,
            provider_id TEXT NOT NULL,
            model_id TEXT NOT NULL,
            display_name TEXT NOT NULL,
            tag TEXT NOT NULL DEFAULT 'Custom',
            supports_tools INTEGER NOT NULL DEFAULT 1,
            is_builtin INTEGER NOT NULL DEFAULT 0,
            created_at REAL NOT NULL,
            UNIQUE(provider_id, model_id)
        );
        """
    )

    now = time.time()
    cfg = get_settings()
    ollama_default = cfg.ollama_model.removeprefix("ollama/")
    for pid, label, default_url in DEFAULT_PROVIDERS:
        url = cfg.ollama_api_base if pid == "ollama" else default_url
        conn.execute(
            "INSERT OR IGNORE INTO provider_configs (provider_id, label, base_url, encrypted_api_key, updated_at) VALUES (?, ?, ?, '', ?)",
            (pid, label, url, now),
        )

    for mid, pid, model_id, display_name, tag, tools_flag in DEFAULT_MODELS:
        conn.execute(
            """
            INSERT OR IGNORE INTO custom_models
                (id, provider_id, model_id, display_name, tag, supports_tools, is_builtin, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (mid, pid, model_id, display_name, tag, tools_flag, now),
        )

    seeded = conn.execute("SELECT value FROM app_settings WHERE key = 'models_seeded'").fetchone()
    if not seeded:
        defaults = {
            "default_provider": "ollama",
            "default_model": ollama_default,
            "auto_fallback_ollama": "1",
            "request_timeout_seconds": "0",
            "active_persona": "auto",
            "persona_custom_note": "",
            "default_voice_path": cfg.piper_voice_path,
            "robot_enabled": "0",
            "robot_tts_enabled": "0",
            "robot_device_id": "rufus-001",
            "island_tts_muted": "0",
            "island_notifications_enabled": "1",
            "island_music_enabled": "1",
            "island_auto_collapse_seconds": "6",
            "models_seeded": "1",
        }
        for k, v in defaults.items():
            conn.execute("INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)", (k, v))

    return conn


def _get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def _env_api_key_for_provider(provider_id: str) -> str:
    env_map = {
        "gemini": "GEMINI_API_KEY",
        "anthropic": "ANTHROPIC_API_KEY",
        "nebius": "NEBIUS_API_KEY",
        "groq": "GROQ_API_KEY",
        "custom": "OPENAI_API_KEY",
    }
    var = env_map.get(provider_id)
    return (os.getenv(var, "") if var else "").strip()


def get_decrypted_provider_credentials(provider_id: str) -> dict[str, Any]:
    pid = provider_id if provider_id in VALID_PROVIDERS else "ollama"
    cfg = get_settings()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM provider_configs WHERE provider_id = ?", (pid,)).fetchone()
    base_url = str(row["base_url"] or "") if row else ""
    if pid == "ollama" and not base_url:
        base_url = cfg.ollama_api_base
    encrypted = str(row["encrypted_api_key"] or "") if row else ""
    api_key = _dpapi_unprotect(encrypted) or _env_api_key_for_provider(pid)
    return {
        "providerId": pid,
        "baseUrl": base_url.rstrip("/"),
        "apiKey": api_key,
    }


def get_effective_llm_defaults() -> dict[str, Any]:
    cfg = get_settings()
    with _connect() as conn:
        provider = _get_meta(conn, "default_provider", "ollama")
        if provider not in VALID_PROVIDERS:
            provider = "ollama"
        model_id = _get_meta(conn, "default_model", cfg.ollama_model.removeprefix("ollama/"))
        auto_fallback = _get_meta(conn, "auto_fallback_ollama", "1") == "1"
        timeout_raw = _get_meta(conn, "request_timeout_seconds", "0")
    try:
        timeout_secs = max(0, int(timeout_raw))
    except ValueError:
        timeout_secs = 0
    return {
        "provider": provider,
        "modelId": model_id,
        "autoFallbackOllama": auto_fallback,
        "requestTimeoutSeconds": timeout_secs,
    }


def get_effective_persona_config() -> dict[str, str]:
    with _connect() as conn:
        persona = _get_meta(conn, "active_persona", "auto")
        if persona not in VALID_PERSONAS:
            persona = "auto"
        note = _get_meta(conn, "persona_custom_note", "")
    return {"activePersona": persona, "personaCustomNote": note}


def get_default_voice_path() -> str:
    cfg = get_settings()
    with _connect() as conn:
        return _get_meta(conn, "default_voice_path", cfg.piper_voice_path) or cfg.piper_voice_path


def get_robot_settings() -> dict[str, Any]:
    with _connect() as conn:
        enabled = _get_meta(conn, "robot_enabled", "0") == "1"
        tts_enabled = _get_meta(conn, "robot_tts_enabled", "0") == "1"
        device_id = _get_meta(conn, "robot_device_id", "rufus-001") or "rufus-001"
        tts_target = _get_meta(conn, "tts_output_target", "auto") or "auto"
        if tts_target not in VALID_TTS_OUTPUT_TARGETS:
            tts_target = "auto"
    return {
        "robotEnabled": enabled,
        "robotTtsEnabled": tts_enabled,
        "robotDeviceId": device_id,
        "ttsOutputTarget": tts_target,
    }


def get_desktop_tts_muted() -> bool:
    with _connect() as conn:
        return _get_meta(conn, "desktop_tts_muted", "0") == "1"


def get_island_settings() -> dict[str, Any]:
    with _connect() as conn:
        tts_muted = _get_meta(conn, "island_tts_muted", "0") == "1"
        notifs_on = _get_meta(conn, "island_notifications_enabled", "1") == "1"
        music_on = _get_meta(conn, "island_music_enabled", "1") == "1"
        raw_sec = _get_meta(conn, "island_auto_collapse_seconds", "6")
    try:
        collapse_sec = max(0, min(60, int(raw_sec)))
    except ValueError:
        collapse_sec = 6
    return {
        "islandTtsMuted": tts_muted,
        "islandNotificationsEnabled": notifs_on,
        "islandMusicEnabled": music_on,
        "islandAutoCollapseSeconds": collapse_sec,
    }


def _fetch_live_ollama_tags(base_url: str) -> tuple[bool, list[str]]:
    url = f"{base_url.rstrip('/')}/api/tags"
    try:
        req = urlrequest.Request(url, method="GET")
        with urlrequest.urlopen(req, timeout=1.5) as resp:
            if resp.status != 200:
                return False, []
            data = json.loads(resp.read().decode("utf-8"))
            names = [str(m.get("name", "")).strip() for m in data.get("models", []) if m.get("name")]
            return True, names
    except Exception:
        return False, []


def get_model_supports_tools(provider_id: str, model_id: str) -> bool:
    clean_model = model_id.removeprefix("ollama/")
    with _connect() as conn:
        row = conn.execute(
            "SELECT supports_tools FROM custom_models WHERE provider_id = ? AND model_id = ?",
            (provider_id, clean_model),
        ).fetchone()
    if row is not None:
        return bool(row["supports_tools"])
    return "moondream" not in clean_model.lower()


def list_all_models(include_live_ollama: bool = True) -> dict[str, Any]:
    with _connect() as conn:
        prov_rows = conn.execute("SELECT * FROM provider_configs").fetchall()
        model_rows = conn.execute("SELECT * FROM custom_models ORDER BY is_builtin DESC, created_at ASC").fetchall()

    cfg = get_settings()
    prov_status: dict[str, dict[str, Any]] = {}
    ollama_url = cfg.ollama_api_base
    for pr in prov_rows:
        pid = str(pr["provider_id"])
        raw_key = _dpapi_unprotect(str(pr["encrypted_api_key"] or "")) or _env_api_key_for_provider(pid)
        if pid == "ollama" and pr["base_url"]:
            ollama_url = str(pr["base_url"])
        prov_status[pid] = {
            "id": pid,
            "label": str(pr["label"]),
            "baseUrl": str(pr["base_url"] or (ollama_url if pid == "ollama" else "")),
            "hasKey": pid == "ollama" or bool(raw_key),
            "maskedKey": mask_secret(raw_key) if raw_key else "",
        }

    ollama_online, live_tags = _fetch_live_ollama_tags(ollama_url) if include_live_ollama else (False, [])
    if "ollama" in prov_status:
        prov_status["ollama"]["online"] = ollama_online

    seen_keys: set[tuple[str, str]] = set()
    models: list[dict[str, Any]] = []
    for mr in model_rows:
        pid = str(mr["provider_id"])
        mid = str(mr["model_id"])
        seen_keys.add((pid, mid))
        models.append(
            {
                "id": str(mr["id"]),
                "providerId": pid,
                "modelId": mid,
                "displayName": str(mr["display_name"]),
                "tag": str(mr["tag"]),
                "supportsTools": bool(mr["supports_tools"]),
                "isBuiltin": bool(mr["is_builtin"]),
                "installed": (mid in live_tags) if (pid == "ollama" and ollama_online) else None,
                "available": prov_status.get(pid, {}).get("hasKey", False),
                "badgeColor": PROVIDER_COLORS.get(pid, "#94a3b8"),
            }
        )

    for tag_name in live_tags:
        if ("ollama", tag_name) in seen_keys:
            continue
        models.append(
            {
                "id": f"ollama-live-{tag_name}",
                "providerId": "ollama",
                "modelId": tag_name,
                "displayName": tag_name,
                "tag": "Local",
                "supportsTools": "moondream" not in tag_name.lower(),
                "isBuiltin": False,
                "installed": True,
                "available": True,
                "badgeColor": PROVIDER_COLORS["ollama"],
            }
        )

    return {
        "providers": [prov_status[pid] for pid, _, _ in DEFAULT_PROVIDERS if pid in prov_status],
        "models": models,
        "ollamaOnline": ollama_online,
    }


def get_settings_snapshot(include_live_ollama: bool = True) -> dict[str, Any]:
    from app.settings.voice_preferences import list_available_voices

    cfg = get_settings()
    defaults = get_effective_llm_defaults()
    persona_cfg = get_effective_persona_config()
    voice_path = get_default_voice_path()
    robot_cfg = get_robot_settings()
    island_cfg = get_island_settings()
    catalog = list_all_models(include_live_ollama=include_live_ollama)
    return {
        "defaultProvider": defaults["provider"],
        "defaultModel": defaults["modelId"],
        "autoFallbackOllama": defaults["autoFallbackOllama"],
        "requestTimeoutSeconds": defaults["requestTimeoutSeconds"],
        **persona_cfg,
        **robot_cfg,
        **island_cfg,
        "desktopTtsMuted": get_desktop_tts_muted(),
        "defaultVoicePath": voice_path,
        "whisperModelSize": cfg.whisper_model_size,
        "voices": list_available_voices(),
        **catalog,
    }


def update_general_settings(
    *,
    default_provider: str | None = None,
    default_model: str | None = None,
    auto_fallback_ollama: bool | None = None,
    request_timeout_seconds: int | None = None,
    active_persona: str | None = None,
    persona_custom_note: str | None = None,
    default_voice_path: str | None = None,
    robot_enabled: bool | None = None,
    robot_tts_enabled: bool | None = None,
    robot_device_id: str | None = None,
    tts_output_target: str | None = None,
    desktop_tts_muted: bool | None = None,
    island_tts_muted: bool | None = None,
    island_notifications_enabled: bool | None = None,
    island_music_enabled: bool | None = None,
    island_auto_collapse_seconds: int | None = None,
) -> dict[str, Any]:
    with _connect() as conn:
        if default_provider is not None:
            if default_provider not in VALID_PROVIDERS:
                raise ValueError(f"Unsupported provider: {default_provider}")
            conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('default_provider', ?)", (default_provider,))
        if default_model is not None:
            clean_m = default_model.strip()[:160]
            if not clean_m:
                raise ValueError("default_model cannot be empty")
            conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('default_model', ?)", (clean_m,))
        if auto_fallback_ollama is not None:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('auto_fallback_ollama', ?)",
                ("1" if auto_fallback_ollama else "0",),
            )
        if request_timeout_seconds is not None:
            secs = max(0, min(3600, int(request_timeout_seconds)))
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('request_timeout_seconds', ?)",
                (str(secs),),
            )
        if active_persona is not None:
            if active_persona not in VALID_PERSONAS:
                raise ValueError(f"Unsupported persona: {active_persona}")
            conn.execute("INSERT OR REPLACE INTO app_settings (key, value) VALUES ('active_persona', ?)", (active_persona,))
        if persona_custom_note is not None:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('persona_custom_note', ?)",
                (persona_custom_note.strip()[:500],),
            )
        if default_voice_path is not None:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('default_voice_path', ?)",
                (default_voice_path.strip(),),
            )
        if robot_enabled is not None:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('robot_enabled', ?)",
                ("1" if robot_enabled else "0",),
            )
        if robot_tts_enabled is not None:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('robot_tts_enabled', ?)",
                ("1" if robot_tts_enabled else "0",),
            )
        if robot_device_id is not None:
            clean_dev = robot_device_id.strip()[:64] or "rufus-001"
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('robot_device_id', ?)",
                (clean_dev,),
            )
        if tts_output_target is not None:
            clean_target = tts_output_target.strip().lower()
            if clean_target not in VALID_TTS_OUTPUT_TARGETS:
                raise ValueError(f"Unsupported tts_output_target: {tts_output_target}")
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('tts_output_target', ?)",
                (clean_target,),
            )
        if desktop_tts_muted is not None:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('desktop_tts_muted', ?)",
                ("1" if desktop_tts_muted else "0",),
            )
        if island_tts_muted is not None:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('island_tts_muted', ?)",
                ("1" if island_tts_muted else "0",),
            )
        if island_notifications_enabled is not None:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('island_notifications_enabled', ?)",
                ("1" if island_notifications_enabled else "0",),
            )
        if island_music_enabled is not None:
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('island_music_enabled', ?)",
                ("1" if island_music_enabled else "0",),
            )
        if island_auto_collapse_seconds is not None:
            secs = max(0, min(60, int(island_auto_collapse_seconds)))
            conn.execute(
                "INSERT OR REPLACE INTO app_settings (key, value) VALUES ('island_auto_collapse_seconds', ?)",
                (str(secs),),
            )
    return get_settings_snapshot(include_live_ollama=False)


def update_provider_config(
    provider_id: str,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    clear_key: bool = False,
) -> dict[str, Any]:
    if provider_id not in VALID_PROVIDERS:
        raise ValueError(f"Unsupported provider: {provider_id}")
    now = time.time()
    with _connect() as conn:
        row = conn.execute("SELECT * FROM provider_configs WHERE provider_id = ?", (provider_id,)).fetchone()
        next_url = str(row["base_url"] or "") if row else ""
        if base_url is not None:
            next_url = base_url.strip().rstrip("/")
        next_enc = str(row["encrypted_api_key"] or "") if row else ""
        if clear_key:
            next_enc = ""
        elif api_key is not None and api_key.strip():
            next_enc = _dpapi_protect(api_key.strip())
        conn.execute(
            "UPDATE provider_configs SET base_url = ?, encrypted_api_key = ?, updated_at = ? WHERE provider_id = ?",
            (next_url, next_enc, now, provider_id),
        )
    return get_settings_snapshot(include_live_ollama=(provider_id == "ollama"))


def add_custom_model(
    provider_id: str,
    model_id: str,
    display_name: str = "",
    tag: str = "Custom",
    supports_tools: bool = True,
) -> dict[str, Any]:
    if provider_id not in VALID_PROVIDERS:
        raise ValueError(f"Unsupported provider: {provider_id}")
    clean_id = (model_id or "").strip()[:160]
    if not clean_id:
        raise ValueError("model_id cannot be empty")
    clean_name = (display_name or "").strip()[:120] or clean_id
    clean_tag = (tag or "").strip()[:24] or "Custom"
    entry_id = f"m-{uuid4().hex[:10]}"
    now = time.time()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO custom_models (id, provider_id, model_id, display_name, tag, supports_tools, is_builtin, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
            ON CONFLICT(provider_id, model_id) DO UPDATE SET
                display_name = excluded.display_name,
                tag = excluded.tag,
                supports_tools = excluded.supports_tools
            """,
            (entry_id, provider_id, clean_id, clean_name, clean_tag, 1 if supports_tools else 0, now),
        )
    return get_settings_snapshot(include_live_ollama=False)


def delete_custom_model(entry_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute("SELECT is_builtin FROM custom_models WHERE id = ?", (entry_id,)).fetchone()
        if not row:
            return None
        if int(row["is_builtin"]):
            raise ValueError("Built-in preset models cannot be deleted.")
        conn.execute("DELETE FROM custom_models WHERE id = ?", (entry_id,))
    return get_settings_snapshot(include_live_ollama=False)


def test_provider_connection(provider_id: str) -> dict[str, Any]:
    if provider_id not in VALID_PROVIDERS:
        raise ValueError(f"Unsupported provider: {provider_id}")
    creds = get_decrypted_provider_credentials(provider_id)
    base_url = creds["baseUrl"]
    api_key = creds["apiKey"]
    t0 = time.perf_counter()

    if provider_id == "ollama":
        online, tags = _fetch_live_ollama_tags(base_url)
        ms = round((time.perf_counter() - t0) * 1000)
        return {
            "ok": online,
            "providerId": provider_id,
            "latencyMs": ms,
            "message": f"Ollama reachable ({len(tags)} local models)" if online else f"Cannot reach {base_url}",
        }

    if not api_key:
        return {
            "ok": False,
            "providerId": provider_id,
            "latencyMs": 0,
            "message": "No API key configured for this provider.",
        }
    if not base_url:
        return {
            "ok": False,
            "providerId": provider_id,
            "latencyMs": 0,
            "message": "Base URL is required.",
        }

    if provider_id == "gemini":
        probe_base = (base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        probe_url = f"{probe_base}/models?key={api_key}"
        headers = {"User-Agent": "Rufus-Desktop/1.0"}
    elif provider_id == "anthropic":
        probe_base = (base_url or "https://api.anthropic.com/v1").rstrip("/")
        probe_url = f"{probe_base}/models"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "User-Agent": "Rufus-Desktop/1.0",
        }
    else:
        probe_url = f"{base_url}/models"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "Rufus-Desktop/1.0",
        }

    req = urlrequest.Request(probe_url, headers=headers, method="GET")
    try:
        with urlrequest.urlopen(req, timeout=8.0) as resp:
            ms = round((time.perf_counter() - t0) * 1000)
            body = json.loads(resp.read().decode("utf-8"))
            items = body.get("data", body.get("models", [])) if isinstance(body, dict) else []
            count = len(items)
            return {
                "ok": 200 <= resp.status < 300,
                "providerId": provider_id,
                "latencyMs": ms,
                "message": f"Connected ({count} models listed) in {ms}ms",
            }
    except urlerror.HTTPError as exc:
        ms = round((time.perf_counter() - t0) * 1000)
        return {
            "ok": False,
            "providerId": provider_id,
            "latencyMs": ms,
            "message": f"HTTP {exc.code}: Invalid API key or endpoint rejected request",
        }
    except Exception as exc:
        ms = round((time.perf_counter() - t0) * 1000)
        return {
            "ok": False,
            "providerId": provider_id,
            "latencyMs": ms,
            "message": f"Connection failed: {exc}",
        }
