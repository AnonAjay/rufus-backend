import sys
from pathlib import Path

import numpy as np
import pytest

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.agent import emotion as emotion_state  # noqa: E402
from app.agent import graph as agent_graph  # noqa: E402
from app.agent import hybrid_memory as hm_mod  # noqa: E402
from app.agent import laya_router  # noqa: E402
from app.agent.tools import get_active_tool_definitions  # noqa: E402
from app.vision import engine as vision_engine  # noqa: E402
from app.vision import face_store as vision_face_store  # noqa: E402
from app.vision import tools as vision_tools  # noqa: E402


@pytest.fixture
def isolated_memory(tmp_path, monkeypatch):
    db_file = tmp_path / "test_memory.db"
    faces_dir = tmp_path / "known_faces"
    menu_file = faces_dir / "menu.json"
    monkeypatch.setattr(hm_mod, "DB_DIR", tmp_path)
    monkeypatch.setattr(hm_mod, "DB_PATH", db_file)
    hm_mod.init_hybrid_database()
    mgr = hm_mod.HybridMemoryManager()
    monkeypatch.setattr(hm_mod, "hybrid_memory", mgr)
    monkeypatch.setattr(vision_tools, "hybrid_memory", mgr)
    monkeypatch.setattr(agent_graph, "hybrid_memory", mgr)
    monkeypatch.setattr(vision_face_store, "hybrid_memory", mgr)
    monkeypatch.setattr(vision_face_store, "KNOWN_FACES_DIR", faces_dir)
    monkeypatch.setattr(vision_face_store, "MENU_FILE", menu_file)
    return mgr


def test_cached_vision_onnx_models_load_and_run_cpu():
    svc = vision_engine.get_vision_service()
    st = svc.models_status()
    assert st["ready"] is True
    assert st["det_present"] and st["rec_present"] and st["emo_present"]

    blank = np.zeros((480, 640, 3), dtype=np.uint8)
    faces = svc.detect_faces(blank)
    assert isinstance(faces, list)
    assert faces == []

    # Verify ArcFace and HSEmotion forward passes with valid dummy aligned/crop inputs
    kps = np.array(
        [[200, 150], [260, 150], [230, 185], [205, 220], [255, 220]],
        dtype=np.float32,
    )
    emb = svc.compute_embedding(blank, kps)
    assert emb.shape == (512,)
    assert pytest.approx(float(np.linalg.norm(emb)), abs=1e-4) == 1.0

    emo = svc.classify_emotion(blank, [180.0, 120.0, 280.0, 250.0], confidence_floor=0.99)
    assert emo["emotion"] == "neutral"
    assert 0.0 <= emo["confidence"] <= 1.0


def test_known_faces_enrollment_and_memory_lookup(isolated_memory):
    emb = np.zeros(512, dtype=np.float32)
    emb[0] = 1.0
    saved = isolated_memory.upsert_known_face(
        name="Tarun",
        relationship="College Friend",
        notes="Testing Rufus robot face recognition demo.",
        embedding_blob=emb.tobytes(),
        thumbnail_b64="",
    )
    assert saved["name"] == "Tarun"

    faces = isolated_memory.list_known_faces(include_blobs=True)
    assert len(faces) == 1
    assert faces[0]["name"] == "Tarun"
    assert len(faces[0]["embedding_blob"]) == 512 * 4

    # Synced automatically to persistent relationship memories
    mems = isolated_memory.get_all_user_memories(category="relationship")
    assert any(m["title"] == "Tarun" for m in mems)

    summary = vision_tools.lookup_person_memory("Tarun")
    assert "Tarun" in summary
    assert "College Friend" in summary

    # Pronoun lookup resolves fresh observed vision state
    emotion_state.set_observed_vision_state(
        emotion="happy",
        person_name="Tarun",
        person_id=saved["id"],
        roboeyes_mood="happy",
    )
    pronoun_summary = vision_tools.lookup_person_memory("him")
    assert "Tarun" in pronoun_summary
    assert emotion_state.get_current_emotion("s1") == "happy"


def test_camera_mode_gate_enforces_island_or_robot_only(isolated_memory, monkeypatch):
    monkeypatch.setattr(
        vision_tools,
        "get_robot_settings",
        lambda: {"robotEnabled": False, "robotDeviceId": "rufus-001"},
    )
    with vision_tools.use_client_mode("desktop"):
        blocked = vision_tools.identify_person_on_camera()
        assert blocked.startswith("Blocked:")

    called = {"count": 0}

    def fake_scan(enrolled):
        called["count"] += 1
        return {
            "face_detected": True,
            "face_count": 1,
            "recognized": True,
            "person_id": enrolled[0]["id"],
            "name": "Tarun",
            "relationship": "College Friend",
            "notes": "Demo buddy",
            "similarity": 0.72,
            "emotion": "happy",
            "raw_emotion": "Happiness",
            "emotion_confidence": 0.89,
            "roboeyes_mood": "happy",
            "frames_analyzed": 4,
            "latency_ms": 180,
        }

    emb = np.ones(512, dtype=np.float32) / np.sqrt(512.0)
    isolated_memory.upsert_known_face(
        name="Tarun",
        relationship="College Friend",
        notes="Demo buddy",
        embedding_blob=emb.tobytes(),
    )
    monkeypatch.setattr(vision_tools, "identify_and_analyze_webcam", fake_scan)
    monkeypatch.setattr(vision_tools.mqtt_client, "is_mqtt_connected", lambda: False)

    with vision_tools.use_client_mode("island"):
        ok_res = vision_tools.identify_person_on_camera()
        assert called["count"] == 1
        assert "Recognized on camera: Tarun" in ok_res
        assert "Mood: happy" in ok_res


def test_laya_routing_and_tool_scoping_for_camera_and_person_memory(isolated_memory):
    emb = np.ones(512, dtype=np.float32) / np.sqrt(512.0)
    isolated_memory.upsert_known_face(
        name="Tarun",
        relationship="College Friend",
        notes="Builds drones",
        embedding_blob=emb.tobytes(),
    )

    cam_cls = laya_router.classify_with_fallback("Hey Rufus who is on camera")
    assert cam_cls["action_type"] == "action"

    mem_cls = laya_router.classify_with_fallback("Hey Rufus tell me about Tarun")
    assert mem_cls["action_type"] == "action"

    all_tools = get_active_tool_definitions()
    cam_names = {t["name"] for t in agent_graph.scope_tools_for_query("Hey Rufus who is on camera", all_tools)}
    assert cam_names == {"identify_person_on_camera", "lookup_person_memory"}

    mem_names = {t["name"] for t in agent_graph.scope_tools_for_query("Hey Rufus tell me about Tarun", all_tools)}
    assert "lookup_person_memory" in mem_names


def test_folder_and_menu_json_store_lifecycle(isolated_memory):
    import json

    img = np.zeros((240, 240, 3), dtype=np.uint8)
    emb = np.ones(512, dtype=np.float32) / np.sqrt(512.0)
    saved = vision_face_store.save_enrolled_folder(
        name="Tarun Sharma",
        relationship="College Friend",
        description="Robotics lab partner",
        images_bgr=[img],
        embedding_vec=emb,
        thumbnail_b64="dGVzdA==",
    )

    person_dir = vision_face_store.KNOWN_FACES_DIR / "tarun-sharma"
    assert person_dir.is_dir()
    assert (person_dir / "ref_01.jpg").exists()
    prof = json.loads((person_dir / "profile.json").read_text(encoding="utf-8"))
    assert prof["name"] == "Tarun Sharma"
    assert prof["description"] == "Robotics lab partner"

    menu = json.loads(vision_face_store.MENU_FILE.read_text(encoding="utf-8"))
    assert menu["count"] == 1
    assert menu["people"][0]["folder"] == "tarun-sharma"

    assert vision_face_store.delete_enrolled_folder(saved["id"]) is True
    assert not person_dir.exists()
    menu_after = json.loads(vision_face_store.MENU_FILE.read_text(encoding="utf-8"))
    assert menu_after["count"] == 0
