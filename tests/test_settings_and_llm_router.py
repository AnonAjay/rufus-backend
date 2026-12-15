import asyncio
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent import graph as agent_graph
from app.agent import hybrid_memory as hm_mod
from app.agent import llm_router
from app.agent.router import router as agent_router
from app.settings import settings_store
from app.settings.router import router as settings_router


def _isolate(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(settings_store, "DB_PATH", tmp_path / "settings.db")
    monkeypatch.setattr(hm_mod, "DB_PATH", tmp_path / "rufus_memory.db")
    hm_mod.init_hybrid_database()


def _fake_litellm_resp(text: str, model: str = "test"):
    msg = SimpleNamespace(content=text, tool_calls=[])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], model=model)


def test_dpapi_key_masking_and_custom_models_crud(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)

    app = FastAPI()
    app.include_router(settings_router)
    client = TestClient(app)

    raw_secret = "neb_secret_token_abcd7890"
    res = client.put("/settings/providers/nebius", json={"api_key": raw_secret})
    assert res.status_code == 200
    snap = res.json()
    assert snap["defaultProvider"] == "ollama"
    assert snap["defaultModel"] == "llama3.2:latest"
    provider_ids = {p["id"] for p in snap["providers"]}
    assert {"ollama", "gemini", "anthropic", "nebius", "groq", "custom"}.issubset(provider_ids)
    nebius = next(p for p in snap["providers"] if p["id"] == "nebius")
    assert nebius["hasKey"] is True
    assert nebius["maskedKey"] == "••••7890"
    assert raw_secret not in res.text

    # Decrypted internally only
    creds = settings_store.get_decrypted_provider_credentials("nebius")
    assert creds["apiKey"] == raw_secret

    # Add multiple custom models under Nebius & Groq, then delete one
    r_add1 = client.post(
        "/settings/models",
        json={"provider_id": "nebius", "model_id": "nvidia/llama-3.1-nemotron-70b-instruct", "display_name": "Nemotron 70B"},
    )
    assert r_add1.status_code == 200
    assert any(m["modelId"] == "nvidia/llama-3.1-nemotron-70b-instruct" for m in r_add1.json()["models"])

    r_add2 = client.post(
        "/settings/models",
        json={"provider_id": "groq", "model_id": "mixtral-8x7b-32768", "display_name": "Mixtral 8x7B"},
    )
    assert r_add2.status_code == 200
    mixtral = next(m for m in r_add2.json()["models"] if m["modelId"] == "mixtral-8x7b-32768")

    r_del = client.delete(f"/settings/models/{mixtral['id']}")
    assert r_del.status_code == 200
    assert not any(m["modelId"] == "mixtral-8x7b-32768" for m in r_del.json()["models"])

    # Clear key removes secret
    cleared = client.put("/settings/providers/nebius", json={"clear_key": True}).json()
    nebius_after = next(p for p in cleared["providers"] if p["id"] == "nebius")
    assert nebius_after["hasKey"] is False
    assert nebius_after["maskedKey"] == ""


def test_cloud_routing_infinite_timeout_and_ollama_fallback(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)
    settings_store.update_provider_config("groq", api_key="groq_test_key_1234")
    settings_store.update_general_settings(
        default_provider="groq",
        default_model="llama-3.3-70b-versatile",
        auto_fallback_ollama=True,
        request_timeout_seconds=0,
    )

    captured_calls = []

    def fake_completion_ok(**kwargs):
        captured_calls.append(kwargs)
        return _fake_litellm_resp("Groq reply ok")

    monkeypatch.setattr(llm_router, "completion", fake_completion_ok)
    res = asyncio.run(llm_router.get_completion([{"role": "user", "content": "hi"}]))
    assert str(res) == "Groq reply ok"
    assert res.model_used == "groq/llama-3.3-70b-versatile"
    assert captured_calls[0]["model"] == "openai/llama-3.3-70b-versatile"
    assert captured_calls[0]["api_base"] == "https://api.groq.com/openai/v1"
    assert "timeout" not in captured_calls[0]  # 0 => unlimited timeout

    # Simulate Groq 429 error -> falls back cleanly to local Ollama
    def fake_completion_fallback(**kwargs):
        if kwargs["model"].startswith("openai/"):
            raise RuntimeError("429 Too Many Requests")
        return _fake_litellm_resp("Local Ollama rescue")

    monkeypatch.setattr(llm_router, "completion", fake_completion_fallback)
    res_fb = asyncio.run(llm_router.get_completion([{"role": "user", "content": "hi"}]))
    assert str(res_fb) == "Local Ollama rescue"
    assert "(fallback)" in res_fb.model_used

    # Gemini & Anthropic native LiteLLM prefix routing
    settings_store.update_provider_config("gemini", api_key="AIza_test_key_123")
    settings_store.update_provider_config("anthropic", api_key="sk-ant-test-key-456")
    seen_models = []

    def fake_completion_cloud(**kwargs):
        seen_models.append(kwargs["model"])
        return _fake_litellm_resp("cloud ok")

    monkeypatch.setattr(llm_router, "completion", fake_completion_cloud)
    with llm_router.use_llm_selection(provider="gemini", model_id="gemini-2.5-flash"):
        res_gem = asyncio.run(llm_router.get_completion([{"role": "user", "content": "hi"}]))
    with llm_router.use_llm_selection(provider="anthropic", model_id="claude-sonnet-4-20250514"):
        res_ant = asyncio.run(llm_router.get_completion([{"role": "user", "content": "hi"}]))
    assert res_gem.model_used == "gemini/gemini-2.5-flash"
    assert res_ant.model_used == "anthropic/claude-sonnet-4-20250514"
    assert seen_models == ["gemini/gemini-2.5-flash", "anthropic/claude-sonnet-4-20250514"]


def test_session_model_override_and_persona_setting(monkeypatch, tmp_path: Path):
    _isolate(monkeypatch, tmp_path)
    settings_store.update_provider_config("nebius", api_key="neb_key_9999")
    settings_store.update_general_settings(
        default_provider="ollama",
        default_model="llama3.2:latest",
        active_persona="coder",
    )

    app = FastAPI()
    app.include_router(agent_router)
    client = TestClient(app)

    sid = "sess-override-1"
    r_patch = client.patch(
        f"/agent/sessions/{sid}/model",
        json={"provider": "nebius", "model_id": "nvidia/nemotron-4-340b-instruct"},
    )
    assert r_patch.status_code == 200
    assert hm_mod.hybrid_memory.get_session_model(sid) == {
        "provider": "nebius",
        "model_id": "nvidia/nemotron-4-340b-instruct",
    }

    seen_models = []

    def fake_completion(**kwargs):
        seen_models.append(kwargs["model"])
        return _fake_litellm_resp("Here is the code.")

    monkeypatch.setattr(llm_router, "completion", fake_completion)
    state = asyncio.run(agent_graph.run_agent(sid, "Write a binary search function", persona="auto"))
    assert state["persona"] == "coder"
    assert seen_models and seen_models[0] == "openai/nvidia/nemotron-4-340b-instruct"
