import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import logging
from typing import Any, Iterator

from litellm import completion

from app.config import get_settings
from app.settings.settings_store import (
    get_decrypted_provider_credentials,
    get_effective_llm_defaults,
    get_model_supports_tools,
)

logger = logging.getLogger(__name__)

_llm_override_ctx: ContextVar[tuple[str | None, str | None]] = ContextVar(
    "llm_override_ctx", default=(None, None)
)


@contextmanager
def use_llm_selection(provider: str | None = None, model_id: str | None = None) -> Iterator[None]:
    """Scope a request or task to an explicit provider/model without mutating global settings."""
    token = _llm_override_ctx.set(((provider or "").strip() or None, (model_id or "").strip() or None))
    try:
        yield
    finally:
        _llm_override_ctx.reset(token)


class CompletionResult(str):
    model_used: str
    tool_calls: list[dict]

    def __new__(cls, value: str, model_used: str, tool_calls: list[dict] | None = None) -> "CompletionResult":
        instance = str.__new__(cls, value)
        instance.model_used = model_used
        instance.tool_calls = tool_calls or []
        return instance


class LLMServiceUnavailableError(RuntimeError):
    """Raised when the configured LLM provider is unavailable."""


def _extract_reply_and_tool_calls(
    response: Any,
    tools_provided: bool = False,
    allowed_tool_names: set[str] | None = None,
) -> tuple[str, list[dict]]:
    message = response.choices[0].message
    content = getattr(message, "content", "") or ""

    if not tools_provided:
        return content, []

    tool_calls_raw = getattr(message, "tool_calls", None) or []

    extracted_calls = []
    for tc in tool_calls_raw:
        func = getattr(tc, "function", None) or (tc.get("function") if isinstance(tc, dict) else None)
        if func:
            name = getattr(func, "name", None) or (func.get("name") if isinstance(func, dict) else "")
            args_raw = getattr(func, "arguments", None) or (func.get("arguments") if isinstance(func, dict) else "{}")
            if isinstance(args_raw, str):
                import json
                try:
                    args = json.loads(args_raw)
                except Exception:
                    args = {}
            elif isinstance(args_raw, dict):
                args = args_raw
            else:
                args = {}
            if name:
                if not allowed_tool_names or name in allowed_tool_names:
                    extracted_calls.append({"name": name, "arguments": args})

    # Fallback parsing for models outputting JSON tool calls in plain text
    if not extracted_calls and content and "{" in content and "}" in content:
        import json
        import re
        json_match = re.search(r"\{.*\}", content, re.DOTALL)
        if json_match:
            try:
                data = json.loads(json_match.group(0))
                tool_name = data.get("tool") or data.get("name") or data.get("action")
                args = data.get("arguments") or data.get("parameters") or {
                    k: v for k, v in data.items() if k not in {"tool", "name", "action"}
                }
                if tool_name and isinstance(args, dict):
                    if allowed_tool_names and tool_name in allowed_tool_names:
                        extracted_calls.append({"name": tool_name, "arguments": args})
            except Exception:
                pass

    return content, extracted_calls


def _build_error_message(exc: Exception, provider: str = "ollama", model_name: str | None = None) -> str:
    settings = get_settings()
    original_error = str(exc) or exc.__class__.__name__
    if provider == "ollama":
        target_model = model_name or settings.ollama_model
        return (
            "Ollama request failed. "
            f"Configured model={target_model}, "
            f"ollama_api_base={settings.ollama_api_base}, "
            f"timeout={settings.ollama_timeout}s. "
            "Check that `ollama serve` is running, "
            f"the model is pulled with `ollama pull {target_model.removeprefix('ollama/')}`, "
            "and OLLAMA_API_BASE is reachable. "
            f"Original error: {original_error}"
        )
    return f"{provider.capitalize()} request failed for model={model_name or 'unknown'}: {original_error}"


def _format_tools(tools: list[dict] | None) -> tuple[list[dict], set[str]]:
    allowed: set[str] = set()
    formatted: list[dict] = []
    if not tools:
        return formatted, allowed
    for t in tools:
        name = t.get("name") or t.get("function", {}).get("name")
        if name:
            allowed.add(name)
        if "parameters" in t and "type" not in t:
            formatted.append({"type": "function", "function": t})
        else:
            formatted.append(t)
    return formatted, allowed


def _resolve_target() -> tuple[str, str, bool, int]:
    defaults = get_effective_llm_defaults()
    ctx_provider, ctx_model = _llm_override_ctx.get()

    provider = ctx_provider or defaults["provider"]
    model_id = ctx_model or defaults["modelId"]

    if ctx_model and not ctx_provider:
        # Infer provider from model prefix or catalog if caller passed only model_id
        lowered = ctx_model.lower()
        if lowered.startswith("gemini"):
            provider = "gemini"
        elif lowered.startswith("claude"):
            provider = "anthropic"
        elif lowered.startswith("nvidia/") or "nemotron" in lowered or "meta-llama/" in lowered:
            provider = "nebius"
        elif "versatile" in lowered or "instant" in lowered or lowered.startswith("groq/"):
            provider = "groq"
        elif lowered.startswith("gpt-"):
            provider = "custom"
        elif lowered.startswith("ollama/"):
            provider = "ollama"

    return (
        provider,
        model_id.removeprefix("ollama/"),
        bool(defaults["autoFallbackOllama"]),
        int(defaults["requestTimeoutSeconds"]),
    )


async def _invoke_provider(
    provider: str,
    model_id: str,
    messages: list[dict],
    tools: list[dict] | None,
    timeout_seconds: int,
) -> CompletionResult:
    settings = get_settings()
    creds = get_decrypted_provider_credentials(provider)
    formatted_tools, allowed_tool_names = _format_tools(tools)

    if provider == "ollama":
        litellm_model = f"ollama/{model_id.removeprefix('ollama/')}"
        api_base = creds["baseUrl"] or settings.ollama_api_base
        api_key = "ollama"
        display_model = litellm_model
    elif provider == "gemini":
        clean_id = model_id.removeprefix("gemini/")
        litellm_model = f"gemini/{clean_id}"
        default_gemini = "https://generativelanguage.googleapis.com/v1beta"
        api_base = creds["baseUrl"] if creds["baseUrl"] and creds["baseUrl"] != default_gemini else None
        api_key = creds["apiKey"]
        display_model = litellm_model
        if not api_key:
            raise LLMServiceUnavailableError(
                "No API key configured for Google Gemini. Add one in Settings -> AI Engine."
            )
    elif provider == "anthropic":
        clean_id = model_id.removeprefix("anthropic/")
        litellm_model = f"anthropic/{clean_id}"
        default_anthropic = "https://api.anthropic.com/v1"
        api_base = creds["baseUrl"] if creds["baseUrl"] and creds["baseUrl"] != default_anthropic else None
        api_key = creds["apiKey"]
        display_model = litellm_model
        if not api_key:
            raise LLMServiceUnavailableError(
                "No API key configured for Anthropic Claude. Add one in Settings -> AI Engine."
            )
    else:
        clean_id = model_id.removeprefix("openai/")
        litellm_model = f"openai/{clean_id}"
        api_base = creds["baseUrl"]
        api_key = creds["apiKey"]
        display_model = f"{provider}/{clean_id}"
        if not api_key:
            raise LLMServiceUnavailableError(
                f"No API key configured for {provider}. Add one in Settings -> AI Engine."
            )

    kwargs: dict[str, Any] = {
        "model": litellm_model,
        "messages": messages,
        "api_key": api_key,
        "max_tokens": 1000,
        "stop": ["\n### User:", "\nUser:", "\n### Human:", "\nHuman:"],
    }
    if api_base:
        kwargs["api_base"] = api_base
    if timeout_seconds > 0:
        kwargs["timeout"] = timeout_seconds

    supports_native_tools = bool(formatted_tools) and get_model_supports_tools(provider, model_id)
    if supports_native_tools:
        kwargs["tools"] = formatted_tools

    async def _call(call_kwargs: dict[str, Any]) -> Any:
        coro = asyncio.to_thread(completion, **call_kwargs)
        if timeout_seconds > 0:
            return await asyncio.wait_for(coro, timeout=timeout_seconds + 2)
        return await coro

    try:
        try:
            response = await _call(kwargs)
        except Exception as exc:
            err_lower = str(exc).lower()
            if supports_native_tools and ("tool" in err_lower or "function" in err_lower):
                logger.info("Provider %s rejected native tools for %s; retrying text JSON mode", provider, model_id)
                kwargs.pop("tools", None)
                response = await _call(kwargs)
            else:
                raise
    except TimeoutError as exc:
        raise LLMServiceUnavailableError(_build_error_message(exc, provider, display_model)) from exc
    except LLMServiceUnavailableError:
        raise
    except Exception as exc:
        if provider == "ollama" or exc.__class__.__module__.startswith("litellm") or exc.__class__.__module__.startswith("openai"):
            raise LLMServiceUnavailableError(_build_error_message(exc, provider, display_model)) from exc
        raise

    content, tool_calls = _extract_reply_and_tool_calls(
        response,
        tools_provided=bool(tools),
        allowed_tool_names=allowed_tool_names,
    )
    return CompletionResult(content, display_model, tool_calls)


async def get_completion(messages: list[dict], tools: list[dict] | None = None) -> CompletionResult:
    provider, model_id, auto_fallback, timeout_seconds = _resolve_target()
    try:
        return await _invoke_provider(provider, model_id, messages, tools, timeout_seconds)
    except Exception as exc:
        if provider != "ollama" and auto_fallback:
            logger.warning(
                "Cloud inference failed for %s/%s (%s); falling back to local Ollama.",
                provider,
                model_id,
                exc,
            )
            fallback_model = get_settings().ollama_model.removeprefix("ollama/")
            res = await _invoke_provider("ollama", fallback_model, messages, tools, timeout_seconds)
            return CompletionResult(str(res), f"{res.model_used} (fallback)", res.tool_calls)
        raise
