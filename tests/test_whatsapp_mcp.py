import asyncio
import json
import sqlite3
from pathlib import Path

from app.agent import graph as agent_graph
from app.mcp_servers.whatsapp import contacts as wa_contacts
from app.mcp_servers.whatsapp import tools as wa_tools


def _isolate_whatsapp_storage(monkeypatch, tmp_path: Path) -> Path:
    db_path = tmp_path / "whatsapp.db"
    contacts_file = tmp_path / "contacts.json"
    monkeypatch.setattr(wa_contacts, "DB_PATH", db_path)
    monkeypatch.setattr(wa_tools, "DB_SEARCH_PATHS", [db_path])
    monkeypatch.setattr(wa_tools, "CONTACTS_FILE", contacts_file)
    monkeypatch.setenv("WHATSAPP_BRIDGE_URL", "http://127.0.0.1:19999")
    return db_path


def test_save_contact_unifies_into_sqlite_and_resolves_for_send(monkeypatch, tmp_path: Path):
    db_path = _isolate_whatsapp_storage(monkeypatch, tmp_path)

    msg = wa_tools.save_contact_number("Ansh Mhjn", "7719597855")
    assert "Saved contact 'Ansh Mhjn'" in msg
    assert "+917719597855" in msg
    assert not (tmp_path / "contacts.json").exists()

    resolved = wa_contacts.resolve_best_contact("Ansh")
    assert resolved is not None
    assert resolved["phone"] == "+917719597855"

    search_out = wa_tools.whatsapp_search_contacts("Ansh")
    assert "+917719597855" in search_out

    launched = []
    monkeypatch.setattr(wa_tools.os, "startfile", lambda uri: launched.append(uri))
    monkeypatch.setattr(wa_tools, "_schedule_auto_send", lambda delay_seconds=2.0: None)
    send_out = wa_tools.whatsapp_send_message("Ansh Mhjn", "Hello")
    assert "Message sent to Ansh Mhjn (+917719597855)" in send_out
    assert launched == ["whatsapp://send?phone=917719597855&text=Hello"]
    assert db_path.exists()


def test_save_contact_rejects_short_or_empty_phone(monkeypatch, tmp_path: Path):
    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    res = wa_tools.save_contact_number("Ansh", "123")
    assert "valid contact name and phone number" in res


def test_status_and_list_messages_distinguish_contacts_only_db(monkeypatch, tmp_path: Path):
    db_path = _isolate_whatsapp_storage(monkeypatch, tmp_path)
    wa_tools.save_contact_number("Mom", "+919999999999")

    status = wa_tools.get_whatsapp_status()
    assert status["contacts_database_found"] is True
    assert status["bridge_database_found"] is False
    assert status["contacts_synced"] == 1
    assert status["messages_synced"] == 0
    assert status["mode"] == "windows_uri_protocol"

    list_out = wa_tools.whatsapp_list_messages(chat="Mom")
    assert "background message sync is currently offline" in list_out.lower()

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("CREATE TABLE messages (chat_jid TEXT, sender TEXT, content TEXT, timestamp TEXT)")
        conn.execute("INSERT INTO messages VALUES ('9199@s.whatsapp.net', 'Mom', 'Buy milk', '2026-12-14T09:00:00Z')")
        conn.execute("INSERT INTO messages VALUES ('9188@s.whatsapp.net', 'Ansh', 'Code review ready', '2026-12-14T09:05:00Z')")

    status2 = wa_tools.get_whatsapp_status()
    assert status2["bridge_database_found"] is True
    assert status2["messages_synced"] == 2
    assert status2["mode"] == "bridge_sqlite"

    mom_msgs = wa_tools.whatsapp_list_messages(chat="Mom", limit=5)
    assert "Buy milk" in mom_msgs
    assert "Code review ready" not in mom_msgs

    last_ansh = wa_tools.whatsapp_get_last_interaction("Ansh")
    assert "Code review ready" in last_ansh


def test_legacy_contacts_json_migrates_into_sqlite(monkeypatch, tmp_path: Path):
    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    (tmp_path / "contacts.json").write_text(json.dumps({"rohan": "+919811112222"}), encoding="utf-8")

    search_out = wa_tools.whatsapp_search_contacts("rohan")
    assert "+919811112222" in search_out
    resolved = wa_contacts.resolve_best_contact("rohan")
    assert resolved is not None and resolved["phone"] == "+919811112222"


def test_db_search_paths_are_absolute():
    assert all(p.is_absolute() for p in wa_tools.DB_SEARCH_PATHS)


def test_disambiguation_and_multi_token_resolution(monkeypatch, tmp_path: Path):
    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    wa_contacts.save_or_update_contact("Ansh Mahajan", "+917719597855", notes="close friend")
    wa_contacts.save_or_update_contact("Ansh Sharma", "+919811112222", notes="work")
    wa_contacts.bump_interaction("917719597855@s.whatsapp.net")

    launched = []
    monkeypatch.setattr(wa_tools.os, "startfile", lambda uri: launched.append(uri))
    monkeypatch.setattr(wa_tools, "_schedule_auto_send", lambda delay_seconds=2.0: None)

    ambiguous = wa_tools.whatsapp_send_message("Ansh", "Hi")
    assert "Multiple contacts match 'Ansh'" in ambiguous
    assert "Ansh Mahajan (+917719597855)" in ambiguous
    assert "Ansh Sharma (+919811112222)" in ambiguous
    assert launched == []

    by_digits = wa_tools.whatsapp_send_message("Ansh 855", "Hi")
    assert "Message sent to Ansh Mahajan (+917719597855)" in by_digits
    assert len(launched) == 1

    by_notes = wa_tools.whatsapp_send_message("close friend Ansh", "Yo")
    assert "Message sent to Ansh Mahajan (+917719597855)" in by_notes
    assert len(launched) == 2


def test_fuzzy_phonetic_stt_typo_prompts_instead_of_sending(monkeypatch, tmp_path: Path):
    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    wa_contacts.save_or_update_contact("Ansh Mahajan", "+917719597855")

    launched = []
    monkeypatch.setattr(wa_tools.os, "startfile", lambda uri: launched.append(uri))

    for typo in ["Ans", "Aans"]:
        res = wa_tools.whatsapp_send_message(typo, "Hey")
        assert "Did you mean Ansh Mahajan (+917719597855)?" in res
        assert launched == []

    unrelated = wa_tools.whatsapp_send_message("Zzzzz", "Hey")
    assert "don't have a phone number" in unrelated.lower()


def test_vcf_bulk_import_and_top_names(monkeypatch, tmp_path: Path):
    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    vcf = (
        "BEGIN:VCARD\nVERSION:3.0\nFN:Ansh Mahajan\nTEL;TYPE=CELL:+917719597855\nEND:VCARD\n"
        "BEGIN:VCARD\nVERSION:3.0\nFN:NoNumber\nTEL:\nEND:VCARD\n"
        "BEGIN:VCARD\nVERSION:3.0\nFN:Mom\nTEL;TYPE=HOME:9988776655\nEND:VCARD\n"
    )
    stats = wa_contacts.import_contacts_vcf(vcf)
    assert stats == {"imported": 2, "skipped": 1}
    names = wa_contacts.get_top_contact_names(limit=10)
    assert "Ansh Mahajan" in names and "Mom" in names


def test_tools_node_preserves_whatsapp_clarification_instead_of_claiming_sent(monkeypatch, tmp_path: Path):
    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    wa_contacts.save_or_update_contact("Ansh Mahajan", "+917719597855")
    wa_contacts.save_or_update_contact("Ansh Sharma", "+919811112222")

    monkeypatch.setattr(agent_graph.hybrid_memory, "save_turn", lambda **kwargs: None)
    monkeypatch.setattr(agent_graph.conversation_memory, "add_message", lambda *args, **kwargs: None)

    state = {
        "session_id": "test-wa-clarif",
        "message": "yes",
        "persona": "companion",
        "reply": "",
        "model_used": "ollama/llama3.2:latest",
        "action_type": "action",
        "confidence": 0.95,
        "actions": [],
        "tool_calls": [{"name": "whatsapp_send_message", "arguments": {"recipient": "Ansh", "message": "Hi"}}],
        "messages": [{"role": "assistant", "content": "Are you sure you want me to send this WhatsApp message?"}],
    }
    out = asyncio.run(agent_graph.tools_node(state))
    assert "Multiple contacts match 'Ansh'" in out["reply"]
    assert "I've sent that message" not in out["reply"]
    assert "Clarification needed for WhatsApp to Ansh" in out["actions"]


def test_multi_turn_disambiguation_and_yes_confirmation_flow(monkeypatch, tmp_path: Path):
    from app.agent import hybrid_memory as hm_mod
    from app.agent.llm_router import CompletionResult

    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    monkeypatch.setattr(hm_mod, "DB_PATH", tmp_path / "rufus_memory.db")
    hm_mod.init_hybrid_database()

    wa_contacts.save_or_update_contact("Ansh Mahajan", "+917719597855", notes="close friend")
    wa_contacts.save_or_update_contact("Ansh Sharma", "+919811112222", notes="work")
    wa_contacts.bump_interaction("917719597855@s.whatsapp.net")

    launched = []
    monkeypatch.setattr(wa_tools.os, "startfile", lambda uri: launched.append(uri))
    monkeypatch.setattr(wa_tools, "_schedule_auto_send", lambda delay_seconds=2.0: None)
    monkeypatch.setattr(
        agent_graph,
        "classify_intent",
        lambda text: {
            "action_type": "action",
            "persona_intent": "companion",
            "confidence": 0.95,
            "source": "mock",
            "reason": "mock",
        },
    )

    async def fake_completion(messages, tools=None):
        return CompletionResult(
            value="",
            model_used="ollama/llama3.2:latest",
            tool_calls=[{"name": "whatsapp_send_message", "arguments": {"recipient": "Ansh", "message": "Be there soon"}}],
        )

    monkeypatch.setattr(agent_graph, "get_completion", fake_completion)

    sid = "test-multi-turn-wa"
    # Turn 1: User asks to send to ambiguous 'Ansh' -> asks selection before yes/no
    turn1 = asyncio.run(agent_graph.run_agent(sid, "Send WhatsApp to Ansh saying Be there soon"))
    assert "Multiple contacts match 'Ansh'" in turn1["reply"]
    assert launched == []

    # Turn 2: User picks 'the first one' -> emits structured authorization card
    turn2 = asyncio.run(agent_graph.run_agent(sid, "the first one"))
    assert "Ansh Mahajan (+917719597855)" in turn2["reply"]
    assert turn2.get("authorization") is not None
    assert turn2["authorization"]["status"] == "pending"
    assert turn2["authorization"]["initialExpiresInSeconds"] == 300
    assert launched == []

    # Turn 3: User replies 'Yes' -> executes deterministically without hitting Laya/LLM
    turn3 = asyncio.run(agent_graph.run_agent(sid, "Yes"))
    assert "sent that message to Ansh Mahajan" in turn3["reply"]
    assert launched == ["whatsapp://send?phone=917719597855&text=Be%20there%20soon"]

    # Stored turn must preserve context (not bare 'Yes')
    saved_msgs = hm_mod.hybrid_memory.get_working_memory(sid, limit=10)
    assert any("confirmed whatsapp_send_message -> Ansh Mahajan" in m["content"] for m in saved_msgs if m["role"] == "user")


def test_pending_action_rejects_not_sure_and_cancels_on_no(monkeypatch, tmp_path: Path):
    from app.agent import hybrid_memory as hm_mod

    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    monkeypatch.setattr(hm_mod, "DB_PATH", tmp_path / "rufus_memory.db")
    hm_mod.init_hybrid_database()

    called = []
    monkeypatch.setattr(agent_graph, "execute_tool", lambda name, args: called.append((name, args)) or "ok")

    sid = "test-cancel-flow"
    hm_mod.hybrid_memory.save_pending_action(
        session_id=sid,
        tool_name="lock_workstation",
        arguments={"confirm": True},
        stage="awaiting_confirmation",
    )
    # 'not sure' must NOT trigger false confirmation
    assert agent_graph._is_confirm_reply("I am not sure") is False

    res_cancel = asyncio.run(agent_graph.run_agent(sid, "no, cancel"))
    assert "Cancelled" in res_cancel["reply"]
    assert called == []
    assert hm_mod.hybrid_memory.get_pending_action(sid) is None


def test_real_mcp_client_session_stdio_whatsapp_server(monkeypatch):
    from app.agent import tools as agent_tools
    from app.mcp_servers.client_manager import McpClientManager, McpServerConfig, BACKEND_DIR
    import app.mcp_servers.client_manager as cm_mod

    async def _run_stdio_roundtrip():
        mgr = McpClientManager(
            servers=[
                McpServerConfig(
                    name="whatsapp",
                    module="app.mcp_servers.whatsapp.server",
                    cwd=BACKEND_DIR,
                    enabled=True,
                )
            ]
        )
        monkeypatch.setattr(cm_mod, "mcp_manager", mgr)
        try:
            statuses = await mgr.connect_all()
            assert statuses == {"whatsapp": True}

            status_info = mgr.get_status()
            assert status_info["servers"]["whatsapp"]["connected"] is True
            expected_tools = {
                "whatsapp_search_contacts",
                "whatsapp_list_messages",
                "whatsapp_list_chats",
                "whatsapp_get_message_context",
                "whatsapp_send_message",
                "whatsapp_get_last_interaction",
                "whatsapp_save_contact",
                "whatsapp_get_status",
            }
            assert expected_tools.issubset(set(status_info["tools"]))

            merged_defs = {t["name"]: t for t in agent_tools.get_active_tool_definitions()}
            assert expected_tools.issubset(set(merged_defs.keys()))
            assert "notes" in merged_defs["whatsapp_save_contact"]["parameters"]["properties"]
            assert {"whatsapp_list_chats", "whatsapp_get_message_context"}.issubset(agent_graph.OBSERVATION_TOOLS)

            # Single-source invariant: fallback TOOL_DEFINITIONS WhatsApp schemas must match live MCP identically
            static_wa = {t["name"]: t for t in agent_tools.TOOL_DEFINITIONS if t["name"].startswith("whatsapp_")}
            live_wa = {t["name"]: t for t in mgr.get_discovered_definitions() if t["name"].startswith("whatsapp_")}
            assert static_wa == live_wa

            raw_status = await agent_tools.execute_tool_async("whatsapp_get_status", {})
            parsed = json.loads(raw_status)
            assert "mode" in parsed

            # Monkeypatched TOOL_REGISTRY must still take precedence (benchmark harness contract)
            monkeypatch.setitem(
                agent_tools.TOOL_REGISTRY,
                "whatsapp_send_message",
                lambda recipient, message: f"STUB:{recipient}:{message}",
            )
            stub_res = await agent_tools.execute_tool_async(
                "whatsapp_send_message",
                {"recipient": "Mom", "message": "Hi"},
            )
            assert stub_res == "STUB:Mom:Hi"
        finally:
            await mgr.close_all()

    asyncio.run(_run_stdio_roundtrip())


def _install_fake_win32(monkeypatch, windows_sequence, fg_hwnd: int, allow_focus: bool):
    import sys
    import types

    calls = {"enum": 0, "keys": [], "fg_hwnd": fg_hwnd}

    class FakeWin32Gui:
        @staticmethod
        def IsWindowVisible(hwnd):
            return True

        @staticmethod
        def GetWindowText(hwnd):
            idx = min(calls["enum"] - 1, len(windows_sequence) - 1)
            return windows_sequence[idx].get(hwnd, "")

        @staticmethod
        def EnumWindows(cb, extra):
            calls["enum"] += 1
            idx = min(calls["enum"] - 1, len(windows_sequence) - 1)
            for hwnd in windows_sequence[idx]:
                cb(hwnd, extra)

        @staticmethod
        def GetForegroundWindow():
            return calls["fg_hwnd"]

        @staticmethod
        def ShowWindow(hwnd, cmd):
            pass

        @staticmethod
        def SetForegroundWindow(hwnd):
            if allow_focus:
                calls["fg_hwnd"] = hwnd

    class FakeWin32Api:
        @staticmethod
        def GetCurrentThreadId():
            return 100

        @staticmethod
        def MapVirtualKey(vk, map_type):
            return 0x1C

        @staticmethod
        def keybd_event(vk, scancode, flags, extra):
            calls["keys"].append((vk, scancode, flags))

    class FakeWin32Process:
        @staticmethod
        def GetWindowThreadProcessId(hwnd):
            return (200, 2000)

        @staticmethod
        def AttachThreadInput(tid1, tid2, attach):
            pass

    fake_con = types.SimpleNamespace(SW_RESTORE=9, VK_RETURN=0x0D, KEYEVENTF_KEYUP=0x0002)
    monkeypatch.setitem(sys.modules, "win32gui", FakeWin32Gui)
    monkeypatch.setitem(sys.modules, "win32api", FakeWin32Api)
    monkeypatch.setitem(sys.modules, "win32con", fake_con)
    monkeypatch.setitem(sys.modules, "win32process", FakeWin32Process)
    return calls


def test_auto_send_aborts_when_whatsapp_window_never_appears(monkeypatch):
    calls = _install_fake_win32(
        monkeypatch,
        windows_sequence=[{1: "Visual Studio Code", 2: "Windows PowerShell"}],
        fg_hwnd=1,
        allow_focus=True,
    )
    ok = wa_tools._send_enter_when_whatsapp_focused(
        delay_seconds=0.0, timeout_seconds=0.02, poll_interval=0.005, settle_seconds=0.0
    )
    assert ok is False
    assert calls["keys"] == []


def test_auto_send_aborts_when_whatsapp_loses_foreground_focus(monkeypatch):
    calls = _install_fake_win32(
        monkeypatch,
        windows_sequence=[{1: "Visual Studio Code", 99: "WhatsApp"}],
        fg_hwnd=1,
        allow_focus=False,
    )
    ok = wa_tools._send_enter_when_whatsapp_focused(
        delay_seconds=0.0, timeout_seconds=0.05, poll_interval=0.005, settle_seconds=0.0
    )
    assert ok is False
    assert calls["keys"] == []


def test_auto_send_polls_until_whatsapp_opens_and_sends_enter_when_focused(monkeypatch):
    calls = _install_fake_win32(
        monkeypatch,
        windows_sequence=[
            {1: "Visual Studio Code"},
            {1: "Visual Studio Code", 99: "WhatsApp"},
        ],
        fg_hwnd=1,
        allow_focus=True,
    )
    ok = wa_tools._send_enter_when_whatsapp_focused(
        delay_seconds=0.0, timeout_seconds=0.5, poll_interval=0.005, settle_seconds=0.0
    )
    assert ok is True
    assert calls["enum"] == 2
    assert calls["keys"] == [(0x0D, 0x1C, 0), (0x0D, 0x1C, 0x0002)]


def test_bridge_http_send_and_offline_fallback(monkeypatch, tmp_path: Path):
    import io
    import urllib.error

    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    wa_contacts.save_or_update_contact("Ansh Mahajan", "+917719597855")

    class _FakeResp:
        def __init__(self, status: int, body: dict):
            self.status = status
            self._body = json.dumps(body).encode("utf-8")

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    launched = []
    monkeypatch.setattr(wa_tools.os, "startfile", lambda uri: launched.append(uri))
    monkeypatch.setattr(wa_tools, "_schedule_auto_send", lambda delay_seconds=1.0: None)

    # 1. Bridge online & sends headlessly -> zero Desktop URI launch
    def fake_urlopen_ok(req, timeout=2.0):
        if req.full_url.endswith("/api/status"):
            return _FakeResp(200, {"online": True, "connected": True})
        if req.full_url.endswith("/api/send"):
            payload = json.loads(req.data.decode("utf-8"))
            assert payload == {"recipient": "+917719597855", "message": "Bridge test"}
            return _FakeResp(200, {"success": True, "message_id": "msg-1"})
        raise AssertionError(f"Unexpected URL {req.full_url}")

    monkeypatch.setattr(wa_tools.urllib.request, "urlopen", fake_urlopen_ok)
    assert wa_tools.get_whatsapp_status()["mode"] == "bridge_http"
    out_ok = wa_tools.whatsapp_send_message("Ansh Mahajan", "Bridge test")
    assert "Message sent to Ansh Mahajan (+917719597855): 'Bridge test'." == out_ok
    assert launched == []

    # 2. Bridge rejects bad payload with HTTP 400 -> return error without URI popup
    def fake_urlopen_400(req, timeout=2.0):
        raise urllib.error.HTTPError(
            req.full_url, 400, "Bad Request", None, io.BytesIO(b'{"error":"invalid jid"}')
        )

    monkeypatch.setattr(wa_tools.urllib.request, "urlopen", fake_urlopen_400)
    out_err = wa_tools.whatsapp_send_message("Ansh Mahajan", "Bad test")
    assert "Failed to send WhatsApp message: invalid jid" == out_err
    assert launched == []

    # 3. Bridge offline -> falls back to whatsapp:// URI
    def fake_urlopen_down(req, timeout=2.0):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(wa_tools.urllib.request, "urlopen", fake_urlopen_down)
    out_fb = wa_tools.whatsapp_send_message("Ansh Mahajan", "Fallback test")
    assert "Message sent to Ansh Mahajan (+917719597855): 'Fallback test'." == out_fb
    assert launched == ["whatsapp://send?phone=917719597855&text=Fallback%20test"]


def test_list_chats_and_message_context_offline_and_synced(monkeypatch, tmp_path: Path):
    db_path = _isolate_whatsapp_storage(monkeypatch, tmp_path)
    wa_tools.save_contact_number("Mom", "+919999999999")

    assert "offline" in wa_tools.whatsapp_list_chats().lower()
    assert "offline" in wa_tools.whatsapp_get_message_context("m2").lower()

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("CREATE TABLE chats (jid TEXT PRIMARY KEY, name TEXT, last_message_time TEXT)")
        conn.execute(
            "CREATE TABLE messages (id TEXT PRIMARY KEY, chat_jid TEXT, sender TEXT, content TEXT, timestamp TEXT, is_from_me INTEGER)"
        )
        conn.execute("INSERT INTO chats VALUES ('9199@s.whatsapp.net', 'Mom', '2026-12-15T09:05:00Z')")
        conn.execute("INSERT INTO chats VALUES ('9188@s.whatsapp.net', 'Ansh', '2026-12-15T08:00:00Z')")
        conn.execute("INSERT INTO messages VALUES ('m1', '9199@s.whatsapp.net', 'Mom', 'Msg 1', '2026-12-15T09:00:00Z', 0)")
        conn.execute("INSERT INTO messages VALUES ('m2', '9199@s.whatsapp.net', 'Me', 'Msg 2 target', '2026-12-15T09:02:00Z', 1)")
        conn.execute("INSERT INTO messages VALUES ('m3', '9199@s.whatsapp.net', 'Mom', 'Msg 3', '2026-12-15T09:05:00Z', 0)")

    chats_out = wa_tools.whatsapp_list_chats(limit=5, query="Mom")
    assert "Mom [9199@s.whatsapp.net]" in chats_out
    assert "Ansh" not in chats_out

    ctx_out = wa_tools.whatsapp_get_message_context("m2", before=1, after=1)
    assert "Msg 1" in ctx_out
    assert "[TARGET] Me: Msg 2 target" in ctx_out
    assert "Msg 3" in ctx_out


def test_import_vcf_endpoint(monkeypatch, tmp_path: Path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.agent.router import router as agent_router

    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    app = FastAPI()
    app.include_router(agent_router)
    client = TestClient(app)

    vcf_bytes = (
        b"BEGIN:VCARD\nVERSION:3.0\nFN:Ansh Mahajan\nTEL:+91 77195 97855\nEND:VCARD\n"
    )
    resp = client.post(
        "/agent/whatsapp/contacts/import-vcf",
        files={"file": ("contacts.vcf", vcf_bytes, "text/vcard")},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["imported"] == 1
    assert wa_contacts.resolve_best_contact("Ansh Mahajan")["phone"] == "+917719597855"


def test_placeholder_numbers_are_rejected(monkeypatch, tmp_path: Path):
    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    launched = []
    monkeypatch.setattr(wa_tools.os, "startfile", lambda uri: launched.append(uri))

    for bad in ("9876543210", "+919876543210", "9976543210", "+1234567890"):
        out = wa_tools.whatsapp_send_message(bad, "Hello")
        assert "Please specify a recipient name or phone number." == out
        assert launched == []


def test_get_last_interaction_resolves_contact_name_and_prefers_incoming_reply(monkeypatch, tmp_path: Path):
    db_path = _isolate_whatsapp_storage(monkeypatch, tmp_path)
    wa_contacts.save_or_update_contact("Test", "+917719597855", notes="approved test")

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "CREATE TABLE messages (id TEXT PRIMARY KEY, chat_jid TEXT, sender TEXT, content TEXT, timestamp TEXT, is_from_me INTEGER)"
        )
        conn.execute(
            "INSERT INTO messages VALUES ('m_out', '917719597855@s.whatsapp.net', 'Me', 'I am busy and will talk later.', '2026-12-15T04:09:40Z', 1)"
        )

    no_reply_yet = wa_tools.whatsapp_get_last_interaction("Test")
    assert "No reply yet from Test" in no_reply_yet
    assert "I am busy and will talk later." in no_reply_yet

    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            "INSERT INTO messages VALUES ('m_in', '917719597855@s.whatsapp.net', 'Ajay Preet Singh', 'Ok bro take care', '2026-12-15T04:10:16Z', 0)"
        )

    got_reply = wa_tools.whatsapp_get_last_interaction("Test")
    assert "Last reply from Ajay Preet Singh" in got_reply
    assert "Ok bro take care" in got_reply

    got_by_10_digits = wa_tools.whatsapp_get_last_interaction("7719597855")
    assert "Ok bro take care" in got_by_10_digits


def test_session_followup_reply_routes_to_whatsapp_action_and_scopes_tools(monkeypatch, tmp_path: Path):
    from app.agent import hybrid_memory as hm_mod
    from app.agent import tools as agent_tools

    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    monkeypatch.setattr(hm_mod, "DB_PATH", tmp_path / "rufus_memory.db")
    hm_mod.init_hybrid_database()

    sid = "test-followup-session"
    hm_mod.hybrid_memory.save_turn(
        session_id=sid,
        user_text="Send message to 7719597855 saying I am busy",
        assistant_reply="I've sent that message to 7719597855 on WhatsApp.",
        actions=["Sent text to 7719597855 on WhatsApp"],
        model_used="pending_action_gate",
    )

    monkeypatch.setattr(
        agent_graph,
        "classify_intent",
        lambda text: {
            "action_type": "speech",
            "persona_intent": "coder",
            "confidence": 0.5867,
            "source": "mock",
            "reason": "mock false speech/coder",
        },
    )

    routed = asyncio.run(
        agent_graph.router_node(
            {
                "session_id": sid,
                "message": "hey rufus did he reply something   ?",
                "persona": "auto",
                "reply": "",
                "model_used": "",
                "action_type": "speech",
                "confidence": 0.0,
                "actions": [],
                "tool_calls": [],
                "messages": [],
            }
        )
    )
    assert routed["action_type"] == "action"
    assert routed["persona"] == "companion"

    recent_actions = hm_mod.hybrid_memory.get_recent_actions(sid)
    scoped = agent_graph.scope_tools_for_query(
        "hey rufus did he reply something   ?",
        agent_tools.TOOL_DEFINITIONS,
        recent_actions=recent_actions,
    )
    scoped_names = {t["name"] for t in scoped}
    assert "whatsapp_get_last_interaction" in scoped_names
    assert "system_volume" not in scoped_names


def test_without_opening_whatsapp_scopes_to_whatsapp_while_open_whatsapp_keeps_open_app(monkeypatch, tmp_path: Path):
    from app.agent import tools as agent_tools

    # Case 1: 'without opening whatsapp, send message...' must stay on WhatsApp tools, NOT open_app
    scoped_send = agent_graph.scope_tools_for_query(
        "send message to Test without opening whatsapp saying hi",
        agent_tools.TOOL_DEFINITIONS,
    )
    send_names = {t["name"] for t in scoped_send}
    assert "whatsapp_send_message" in send_names
    assert "open_app" not in send_names

    # Case 2: 'open whatsapp' alone must still resolve to open_app
    scoped_open = agent_graph.scope_tools_for_query(
        "open whatsapp",
        agent_tools.TOOL_DEFINITIONS,
    )
    open_names = {t["name"] for t in scoped_open}
    assert "open_app" in open_names
    assert "whatsapp_send_message" not in open_names


def test_resolve_contact_falls_back_to_synced_1to1_chats_not_groups(monkeypatch, tmp_path: Path):
    db_path = _isolate_whatsapp_storage(monkeypatch, tmp_path)
    wa_contacts._init_db()
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute("CREATE TABLE chats (jid TEXT PRIMARY KEY, name TEXT, last_message_time TEXT)")
        conn.execute("INSERT INTO chats VALUES ('917626928198@s.whatsapp.net', 'Chota Bheem', '2026-12-15T05:00:00Z')")
        conn.execute("INSERT INTO chats VALUES ('120363430477662864@g.us', 'CSE-A_Cloud Computing', '2026-12-15T05:05:00Z')")

    res_dm = wa_contacts.resolve_contact_candidates("Chota Bheem")
    assert res_dm["match_type"] == "exact"
    assert res_dm["candidates"][0]["phone"] == "+917626928198"

    # Group chats must NEVER resolve as DM send recipients
    res_group = wa_contacts.resolve_contact_candidates("CSE-A_Cloud Computing")
    assert res_group["match_type"] == "none"


def test_structured_authorization_session_reload_and_decide_endpoint(monkeypatch, tmp_path: Path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.agent import hybrid_memory as hm_mod
    from app.agent.llm_router import CompletionResult
    from app.agent.router import router as agent_router

    _isolate_whatsapp_storage(monkeypatch, tmp_path)
    monkeypatch.setattr(hm_mod, "DB_PATH", tmp_path / "rufus_memory.db")
    hm_mod.init_hybrid_database()
    wa_contacts.save_or_update_contact("Test", "+917719597855")

    launched = []
    monkeypatch.setattr(wa_tools.os, "startfile", lambda uri: launched.append(uri))
    monkeypatch.setattr(wa_tools, "_schedule_auto_send", lambda delay_seconds=1.0: None)
    monkeypatch.setattr(
        agent_graph,
        "classify_intent",
        lambda text: {
            "action_type": "action",
            "persona_intent": "companion",
            "confidence": 0.95,
            "source": "mock",
            "reason": "mock",
        },
    )

    async def fake_completion(messages, tools=None):
        return CompletionResult(
            value="",
            model_used="ollama/llama3.2:latest",
            tool_calls=[{"name": "whatsapp_send_message", "arguments": {"recipient": "Test", "message": "Original draft"}}],
        )

    monkeypatch.setattr(agent_graph, "get_completion", fake_completion)

    app = FastAPI()
    app.include_router(agent_router)
    client = TestClient(app)

    sid = "test-hitl-session"
    chat_resp = client.post("/agent/chat", json={"session_id": sid, "message": "Send whatsapp to Test saying Original draft"})
    assert chat_resp.status_code == 200
    body = chat_resp.json()
    assert body["authorization"] is not None
    assert body["authorization"]["status"] == "pending"
    assert body["authorization"]["editableText"] == "Original draft"
    assert body["authorization"]["initialExpiresInSeconds"] == 300
    assert launched == []

    # Switching away and reloading session restores live pending authorization card
    reload_resp = client.get(f"/agent/sessions/{sid}/messages")
    assert reload_resp.status_code == 200
    reloaded_msgs = reload_resp.json()["messages"]
    assert reloaded_msgs[-1]["authorization"]["status"] == "pending"
    assert reloaded_msgs[-1]["authorization"]["initialExpiresInSeconds"] >= 290

    # User edits draft inside SecurityApprovalBox and clicks Approve
    decide_resp = client.post(
        "/agent/approvals/decide",
        json={"session_id": sid, "decision": "approved", "edited_text": "Edited hello"},
    )
    assert decide_resp.status_code == 200
    assert "sent that message to Test" in decide_resp.json()["reply"]
    assert launched == ["whatsapp://send?phone=917719597855&text=Edited%20hello"]

    # After decision, reloading session must NOT show pending card anymore
    after_reload = client.get(f"/agent/sessions/{sid}/messages").json()["messages"]
    assert all("authorization" not in m for m in after_reload)
