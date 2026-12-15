import asyncio
import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.agent import graph as agent_graph
from app.agent import tools as agent_tools
from app.agent.router import router as agent_router
from app.mcp_servers import client_manager as cm_mod
from app.mcp_servers.client_manager import BACKEND_DIR, McpClientManager, McpServerConfig
from app.mcp_servers.spotify import auth as sp_auth
from app.mcp_servers.spotify import tools as sp_tools


from dataclasses import replace

def _isolate_spotify(monkeypatch, tmp_path: Path):
    db_path = tmp_path / "spotify.db"
    monkeypatch.setattr(sp_auth, "DB_PATH", db_path)
    monkeypatch.delenv("SPOTIFY_CLIENT_ID", raising=False)
    base_settings = sp_auth.get_settings()
    monkeypatch.setattr(
        sp_auth,
        "get_settings",
        lambda: replace(base_settings, spotify_client_id=None),
    )
    return db_path


def test_spotify_pkce_auth_flow_and_auto_refresh(monkeypatch, tmp_path: Path):
    _isolate_spotify(monkeypatch, tmp_path)

    app = FastAPI()
    app.include_router(agent_router)
    client = TestClient(app)

    # Unconfigured before Client ID is entered
    st0 = client.get("/agent/spotify/status").json()
    assert st0["configured"] is False
    assert st0["connected"] is False
    assert st0["playback_mode"] == "local_desktop_fallback"

    # Configure Client ID from UI drawer & request PKCE URL
    auth_resp = client.get("/agent/spotify/auth-url?client_id=test_client_id_12345")
    assert auth_resp.status_code == 200
    auth_data = auth_resp.json()
    assert "code_challenge=" in auth_data["auth_url"]
    assert "code_challenge_method=S256" in auth_data["auth_url"]
    assert "playlist-read-private" in auth_data["auth_url"]
    assert "user-library-modify" in auth_data["auth_url"]
    assert "user-top-read" in auth_data["auth_url"]
    state = auth_data["state"]

    # Mock Spotify /api/token + /v1/me profile response (Premium user)
    monkeypatch.setattr(
        sp_auth,
        "_http_form_post",
        lambda url, form: {
            "access_token": "acc-tok-1",
            "refresh_token": "ref-tok-1",
            "expires_in": 3600,
        },
    )
    monkeypatch.setattr(
        sp_auth,
        "_fetch_spotify_profile",
        lambda token: {"display_name": "Ansh", "product": "premium"},
    )

    cb_resp = client.get(f"/agent/spotify/callback?code=authcode123&state={state}")
    assert cb_resp.status_code == 200
    assert "Premium Web API" in cb_resp.text

    st1 = client.get("/agent/spotify/status").json()
    assert st1["connected"] is True
    assert st1["product"] == "premium"
    assert st1["display_name"] == "Ansh"
    assert st1["playback_mode"] == "premium_web_api"

    # Simulate token expiration -> auto-refreshes via refresh_token cleanly
    with sp_auth._connect() as conn:
        conn.execute("UPDATE spotify_account SET expires_at = 1 WHERE id = 1")

    monkeypatch.setattr(
        sp_auth,
        "_http_form_post",
        lambda url, form: {
            "access_token": "acc-tok-refreshed",
            "refresh_token": "ref-tok-2",
            "expires_in": 3600,
        },
    )
    tok, prod = sp_auth.get_valid_access_token()
    assert tok == "acc-tok-refreshed"
    assert prod == "premium"

    # Disconnect clears tokens while preserving saved Client ID
    disc = client.post("/agent/spotify/disconnect").json()
    assert disc["status"]["connected"] is False
    assert disc["status"]["configured"] is True


def test_spotify_premium_403_downgrades_to_local_media_fallback(monkeypatch, tmp_path: Path):
    _isolate_spotify(monkeypatch, tmp_path)
    with sp_auth._connect() as conn:
        conn.execute(
            "INSERT INTO spotify_account (id, client_id, display_name, product, access_token, refresh_token, expires_at, updated_at) "
            "VALUES (1, 'cid', 'FreeUser', 'premium', 'tok', 'ref', 9999999999, 1)"
        )

    sent_keys = []
    monkeypatch.setattr(sp_tools, "_send_media_key", lambda vk: sent_keys.append(vk) or True)
    monkeypatch.setattr(
        sp_tools,
        "_spotify_api_request",
        lambda method, path, token, json_body=None: (403, {"error": {"message": "PREMIUM_REQUIRED"}}),
    )

    out = sp_tools.spotify_control("pause")
    assert "system media controls" in out.lower()
    assert sent_keys == [sp_tools.VK_MEDIA_PLAY_PAUSE]
    assert sp_auth.get_spotify_auth_status()["product"] == "free"


def test_real_mcp_client_session_stdio_spotify_server(monkeypatch, tmp_path: Path):
    async def _run_spotify_roundtrip():
        mgr = McpClientManager(
            servers=[
                McpServerConfig(
                    name="spotify",
                    module="app.mcp_servers.spotify.server",
                    cwd=BACKEND_DIR,
                    enabled=True,
                    namespace_prefix=False,
                    call_timeout_seconds=25.0,
                )
            ]
        )
        monkeypatch.setattr(cm_mod, "mcp_manager", mgr)
        try:
            statuses = await mgr.connect_all()
            assert statuses == {"spotify": True}

            tools_set = set(mgr.get_status()["tools"])
            expected_sp = {"spotify_control", "spotify_get_current_track", "spotify_library"}
            assert expected_sp.issubset(tools_set)
            assert not any(t.startswith("spotify_spotify_") for t in tools_set)

            static_sp = {t["name"]: t for t in agent_tools.TOOL_DEFINITIONS if t["name"] in expected_sp}
            live_sp = {t["name"]: t for t in mgr.get_discovered_definitions() if t["name"] in expected_sp}
            assert static_sp == live_sp

            assert "spotify_get_current_track" in agent_graph.OBSERVATION_TOOLS
            assert "spotify_library" in agent_graph.OBSERVATION_TOOLS
        finally:
            await mgr.close_all()

    asyncio.run(_run_spotify_roundtrip())


def test_spotify_library_playlists_and_like_current(monkeypatch, tmp_path: Path):
    _isolate_spotify(monkeypatch, tmp_path)
    with sp_auth._connect() as conn:
        conn.execute(
            "INSERT INTO spotify_account (id, client_id, display_name, product, access_token, refresh_token, expires_at, updated_at) "
            "VALUES (1, 'cid', 'Tester', 'premium', 'tok', 'ref', 9999999999, 1)"
        )

    calls = []

    def fake_api(method: str, path: str, token: str, json_body=None):
        calls.append((method, path, json_body))
        if method == "GET" and path.startswith("/me/playlists"):
            return 200, {"items": [{"id": "pl1", "name": "Coding Flow", "uri": "spotify:playlist:pl1", "tracks": {"total": 42}}]}
        if method == "GET" and path == "/me/player/currently-playing":
            return 200, {"item": {"id": "trk99", "uri": "spotify:track:trk99", "name": "Midnight City"}}
        if method == "PUT" and path == "/me/tracks":
            return 204, None
        if method == "PUT" and path == "/me/player/play":
            return 204, None
        return 404, {"error": {"message": "Unhandled"}}

    monkeypatch.setattr(sp_tools, "_spotify_api_request", fake_api)

    playlists_out = sp_tools.spotify_library("list_playlists")
    assert "Coding Flow (42 tracks)" in playlists_out

    like_out = sp_tools.spotify_library("like_current")
    assert "Saved 'Midnight City' to your Liked Songs." == like_out

    play_pl_out = sp_tools.spotify_library("play_playlist", "coding")
    assert "Playing playlist 'Coding Flow'" in play_pl_out


def test_spotify_omitted_product_field_defaults_to_premium_until_403(monkeypatch, tmp_path: Path):
    _isolate_spotify(monkeypatch, tmp_path)
    app = FastAPI()
    app.include_router(agent_router)
    client = TestClient(app)

    state = client.get("/agent/spotify/auth-url?client_id=cid_modern_app").json()["state"]
    monkeypatch.setattr(
        sp_auth,
        "_http_form_post",
        lambda url, form: {"access_token": "tok-mod", "refresh_token": "ref-mod", "expires_in": 3600},
    )
    # Modern Development Mode /v1/me omits "product" entirely
    monkeypatch.setattr(
        sp_auth,
        "_fetch_spotify_profile",
        lambda token: {"account_id": "abc", "display_name": "StudentUser", "id": "abc"},
    )
    cb = client.get(f"/agent/spotify/callback?code=code1&state={state}")
    assert cb.status_code == 200
    st = client.get("/agent/spotify/status").json()
    assert st["product"] == "premium"
    assert st["playback_mode"] == "premium_web_api"


def test_spotify_search_reranking_skips_karaoke_and_splits_by_artist(monkeypatch):
    seen_paths = []

    def fake_search_api(method: str, path: str, token: str, json_body=None):
        seen_paths.append(path)
        if "Blinding" in path and "artist%3A" in path:
            return 200, {"tracks": {"items": []}}
        if "Blinding" in path:
            return 200, {
                "tracks": {
                    "items": [
                        {
                            "uri": "spotify:track:karaoke1",
                            "name": "Blinding Lights (Originally Performed By The Weekend) - Karaoke Version",
                            "artists": [{"name": "Urock Karaoke"}],
                            "popularity": 45,
                        },
                        {
                            "uri": "spotify:track:orig1",
                            "name": "Blinding Lights",
                            "artists": [{"name": "The Weeknd"}],
                            "popularity": 92,
                        },
                    ]
                }
            }
        if "Love%20Salary" in path and "Cheema%20Y" in path:
            return 200, {
                "tracks": {
                    "items": [
                        {
                            "uri": "spotify:track:gdfr",
                            "name": "GDFR (feat. Sage The Gemini & LooKas)",
                            "artists": [{"name": "Flo Rida"}],
                            "popularity": 80,
                        },
                        {
                            "uri": "spotify:track:lovesalary",
                            "name": "Love Salary",
                            "artists": [{"name": "Cheema Y"}],
                            "popularity": 74,
                        },
                    ]
                }
            }
        return 200, {"tracks": {"items": []}}

    monkeypatch.setattr(sp_tools, "_spotify_api_request", fake_search_api)

    blinding = sp_tools._search_track("Blinding Lights by the weekend", "tok")
    assert blinding is not None
    assert blinding["uri"] == "spotify:track:orig1"
    assert blinding["artists"] == "The Weeknd"

    love_salary = sp_tools._search_track("Love Salary by Cheema Y", "tok")
    assert love_salary is not None
    assert love_salary["uri"] == "spotify:track:lovesalary"
    assert love_salary["artists"] == "Cheema Y"
    assert any("track%3ALove%20Salary%20artist%3ACheema%20Y" in p for p in seen_paths)


def test_spotify_current_music_routing_and_trusted_recent_actions_followup(monkeypatch):
    from app.agent.laya_router import classify_intent

    res = classify_intent("What is the current music running on spotify ?")
    assert res["action_type"] == "action"

    # Trusted recent_actions follow-up keeps correction/volume turns in action scope without prompt concat
    monkeypatch.setattr(agent_graph.hybrid_memory, "get_recent_actions", lambda sid, limit=4: ["Spotify: Play 'Love Salary'"])
    monkeypatch.setattr(
        agent_graph,
        "classify_intent",
        lambda text: {
            "action_type": "speech",
            "persona_intent": "companion",
            "confidence": 0.045,
            "source": "tier2_action_intent_gate",
        },
    )

    state_correction = asyncio.run(
        agent_graph.router_node(
            {
                "session_id": "s1",
                "message": "the original version not orchestra one",
                "persona": "auto",
                "reply": "",
                "model_used": "",
                "action_type": "",
                "confidence": 0.0,
                "actions": [],
                "tool_calls": [],
                "messages": [],
            }
        )
    )
    assert state_correction["action_type"] == "action"
    assert state_correction["confidence"] >= 0.88

    scoped_sp = {
        t["name"]
        for t in agent_graph.scope_tools_for_query(
            "the original version not orchestra one",
            agent_tools.TOOL_DEFINITIONS,
            recent_actions=["Spotify: Play 'Blinding Lights'"],
        )
    }
    assert {"spotify_control", "spotify_get_current_track", "spotify_library"} == scoped_sp

    scoped_vol = {
        t["name"]
        for t in agent_graph.scope_tools_for_query(
            "its 100%",
            agent_tools.TOOL_DEFINITIONS,
            recent_actions=["Set system volume to 75%"],
        )
    }
    assert "system_volume" in scoped_vol

    # Plain "yes"/"no" must stay speech even after Spotify turn when no HITL pending_action exists
    assert (
        agent_graph._is_media_or_volume_followup(
            "yes",
            recent_actions=["Spotify: Play 'Blinding Lights'"],
            classification_source="tier2_action_intent_gate",
            laya_speech_score=0.025,
        )
        is None
    )
