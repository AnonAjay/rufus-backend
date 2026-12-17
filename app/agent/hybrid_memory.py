import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

DB_DIR = Path(__file__).resolve().parent.parent.parent / "data"
DB_PATH = DB_DIR / "rufus_memory.db"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_connection() -> sqlite3.Connection:
    DB_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row

    # Try loading sqlite-vec extension if installed
    try:
        import sqlite_vec
        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
    except Exception as exc:
        logger.debug("sqlite-vec extension not loaded (will use fallback): %s", exc)

    return conn


def init_hybrid_database() -> None:
    """Initialize SQLite tables for tiered memory (Working Memory, Episodic Summaries, FTS5)."""
    conn = _get_connection()
    try:
        with conn:
            # 1. Sessions table
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    synced INTEGER DEFAULT 0,
                    model_provider TEXT NOT NULL DEFAULT '',
                    model_id TEXT NOT NULL DEFAULT ''
                )
            """)
            session_cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
            if "model_provider" not in session_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN model_provider TEXT NOT NULL DEFAULT ''")
            if "model_id" not in session_cols:
                conn.execute("ALTER TABLE sessions ADD COLUMN model_id TEXT NOT NULL DEFAULT ''")

            # 2. Verbatim messages table (Working Memory Buffer & Full History)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    text TEXT NOT NULL,
                    actions TEXT,
                    model_used TEXT,
                    accuracy TEXT,
                    timestamp TEXT NOT NULL,
                    synced INTEGER DEFAULT 0,
                    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                )
            """)

            # Index for fast session query
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_messages_session_id 
                ON messages(session_id, timestamp)
            """)

            # 3. Episodic Summaries table (Tier 2 - Rolling Condensed Memory)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS episodic_summaries (
                    session_id TEXT PRIMARY KEY,
                    summary TEXT NOT NULL,
                    turn_count INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY(session_id) REFERENCES sessions(id) ON DELETE CASCADE
                )
            """)

            # 4. FTS5 Virtual Table for Sparse BM25 Keyword Search
            conn.execute("""
                CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                    message_id UNINDEXED,
                    session_id UNINDEXED,
                    text,
                    tokenize='porter'
                )
            """)

            # 5. Embedding Archive (Fallback BLOB storage for vectors)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS message_embeddings (
                    message_id TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL,
                    embedding BLOB NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(message_id) REFERENCES messages(id) ON DELETE CASCADE
                )
            """)

            # 6. Persistent Semantic User & Project Memories (Tier 3 - Identity & Project State)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS user_memories (
                    id TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_user_memories_category 
                ON user_memories(category, updated_at DESC)
            """)

            # 7. Ephemeral Multi-Turn Pending Actions (Confirmation & Disambiguation State)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS pending_actions (
                    session_id TEXT PRIMARY KEY,
                    tool_name TEXT NOT NULL,
                    arguments_json TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    candidates_json TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)

            # 8. Enrolled Known Faces (512-D ArcFace Embeddings + Social Context)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS known_faces (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    relationship TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    embedding_blob BLOB NOT NULL,
                    thumbnail_b64 TEXT NOT NULL DEFAULT '',
                    last_emotion TEXT NOT NULL DEFAULT 'neutral',
                    last_seen_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_known_faces_name
                ON known_faces(LOWER(name))
            """)

        logger.info("Local Rufus hybrid memory database initialized at %s", DB_PATH)
    finally:
        conn.close()


class HybridMemoryManager:
    """Manages the 3-Tier Memory Architecture:
    1. Working Memory (Verbatim 8-10 turns for active LLM context).
    2. Episodic Memory (Rolling entity/fact summaries).
    3. Semantic Archive (FTS5 BM25 + Vector Embeddings).
    """

    def __init__(self) -> None:
        init_hybrid_database()

    def ensure_session(self, session_id: str, title: Optional[str] = None) -> Dict[str, Any]:
        """Ensure a session exists; create if missing."""
        conn = _get_connection()
        now = _now_iso()
        try:
            with conn:
                row = conn.execute("SELECT * FROM sessions WHERE id = ?", (session_id,)).fetchone()
                if row:
                    return dict(row)

                session_title = title or "New Conversation"
                conn.execute(
                    "INSERT INTO sessions (id, title, created_at, updated_at, synced) VALUES (?, ?, ?, ?, 0)",
                    (session_id, session_title, now, now),
                )
                return {
                    "id": session_id,
                    "title": session_title,
                    "created_at": now,
                    "updated_at": now,
                    "synced": 0,
                }
        finally:
            conn.close()

    def update_session_title(self, session_id: str, title: str) -> None:
        conn = _get_connection()
        try:
            with conn:
                conn.execute(
                    "UPDATE sessions SET title = ?, updated_at = ?, synced = 0 WHERE id = ?",
                    (title, _now_iso(), session_id),
                )
        finally:
            conn.close()

    def set_session_model(self, session_id: str, provider: str = "", model_id: str = "") -> Dict[str, str]:
        self.ensure_session(session_id)
        clean_provider = (provider or "").strip()
        clean_model = (model_id or "").strip()
        conn = _get_connection()
        try:
            with conn:
                conn.execute(
                    "UPDATE sessions SET model_provider = ?, model_id = ?, updated_at = ? WHERE id = ?",
                    (clean_provider, clean_model, _now_iso(), session_id),
                )
        finally:
            conn.close()
        return {"session_id": session_id, "provider": clean_provider, "model_id": clean_model}

    def get_session_model(self, session_id: str) -> Dict[str, str]:
        conn = _get_connection()
        try:
            row = conn.execute(
                "SELECT model_provider, model_id FROM sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if not row:
                return {"provider": "", "model_id": ""}
            return {
                "provider": str(row["model_provider"] or ""),
                "model_id": str(row["model_id"] or ""),
            }
        finally:
            conn.close()

    def save_turn(
        self,
        session_id: str,
        user_text: str,
        assistant_reply: str,
        actions: Optional[List[str]] = None,
        model_used: Optional[str] = None,
        accuracy: Optional[str] = None,
    ) -> None:
        """Atomically persist a complete conversational turn (User Prompt + Rufus Reply)."""
        conn = _get_connection()
        now = _now_iso()
        user_msg_id = f"user-{uuid.uuid4().hex[:12]}"
        asst_msg_id = f"asst-{uuid.uuid4().hex[:12]}"
        actions_json = json.dumps(actions or [])

        # Auto-title generation from first user prompt if still default
        self.ensure_session(session_id)

        try:
            with conn:
                # Check if session needs a real title
                session_row = conn.execute("SELECT title FROM sessions WHERE id = ?", (session_id,)).fetchone()
                if session_row and session_row["title"] == "New Conversation":
                    # Generate concise 5-8 word title from user prompt
                    words = user_text.strip().split()
                    new_title = " ".join(words[:6]).capitalize()
                    if len(words) > 6:
                        new_title += "..."
                    conn.execute(
                        "UPDATE sessions SET title = ?, updated_at = ?, synced = 0 WHERE id = ?",
                        (new_title, now, session_id),
                    )
                else:
                    conn.execute(
                        "UPDATE sessions SET updated_at = ?, synced = 0 WHERE id = ?",
                        (now, session_id),
                    )

                # Insert user message
                conn.execute(
                    """
                    INSERT INTO messages (id, session_id, sender, text, actions, model_used, accuracy, timestamp, synced)
                    VALUES (?, ?, 'user', ?, NULL, NULL, NULL, ?, 0)
                    """,
                    (user_msg_id, session_id, user_text, now),
                )

                # Insert assistant reply
                conn.execute(
                    """
                    INSERT INTO messages (id, session_id, sender, text, actions, model_used, accuracy, timestamp, synced)
                    VALUES (?, ?, 'assistant', ?, ?, ?, ?, ?, 0)
                    """,
                    (asst_msg_id, session_id, assistant_reply, actions_json, model_used, accuracy, now),
                )

                # Index both messages in FTS5
                conn.execute(
                    "INSERT INTO messages_fts (message_id, session_id, text) VALUES (?, ?, ?)",
                    (user_msg_id, session_id, user_text),
                )
                conn.execute(
                    "INSERT INTO messages_fts (message_id, session_id, text) VALUES (?, ?, ?)",
                    (asst_msg_id, session_id, assistant_reply),
                )

            logger.info("Persisted turn for session %s to local SQLite.", session_id)
        finally:
            conn.close()

    def get_working_memory(self, session_id: str, limit: int = 10) -> List[Dict[str, str]]:
        """Fetch the verbatim Working Memory Buffer (last 8-10 turns) for LLM context."""
        conn = _get_connection()
        try:
            # Query last N messages
            rows = conn.execute(
                """
                SELECT sender, text FROM messages
                WHERE session_id = ?
                ORDER BY timestamp DESC
                LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()

            # Reverse so chronological order (oldest to newest)
            messages = [{"role": r["sender"], "content": r["text"]} for r in reversed(rows)]
            return messages
        finally:
            conn.close()

    def get_recent_actions(self, session_id: str, limit: int = 4) -> List[str]:
        """Return recent assistant action log strings for session-aware follow-up routing."""
        conn = _get_connection()
        try:
            rows = conn.execute(
                """
                SELECT actions FROM messages
                WHERE session_id = ? AND sender = 'assistant' AND actions IS NOT NULL AND actions != '[]'
                ORDER BY timestamp DESC
                LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
            recent: list[str] = []
            for r in rows:
                try:
                    parsed = json.loads(r["actions"])
                    if isinstance(parsed, list):
                        recent.extend(str(item) for item in parsed if item)
                except Exception:
                    continue
            return recent
        finally:
            conn.close()

    def get_session_messages(self, session_id: str) -> List[Dict[str, Any]]:
        """Fetch full chronological turns for UI rendering."""
        conn = _get_connection()
        try:
            rows = conn.execute(
                """
                SELECT id, session_id, sender, text, actions, model_used, accuracy, timestamp
                FROM messages
                WHERE session_id = ?
                ORDER BY timestamp ASC
                """,
                (session_id,),
            ).fetchall()

            result = []
            for r in rows:
                actions = []
                if r["actions"]:
                    try:
                        actions = json.loads(r["actions"])
                    except Exception:
                        actions = []
                result.append({
                    "id": r["id"],
                    "sessionId": r["session_id"],
                    "sender": r["sender"],
                    "text": r["text"],
                    "actions": actions,
                    "modelUsed": r["model_used"],
                    "accuracy": r["accuracy"],
                    "timestamp": r["timestamp"],
                })
            return result
        finally:
            conn.close()

    def list_sessions(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Fetch session list with message counts and last message preview for the History tab."""
        conn = _get_connection()
        try:
            query = """
                SELECT 
                    s.id,
                    s.title,
                    s.created_at,
                    s.updated_at,
                    s.synced,
                    s.model_provider,
                    s.model_id,
                    COUNT(m.id) as message_count,
                    (SELECT text FROM messages WHERE session_id = s.id ORDER BY timestamp DESC LIMIT 1) as last_message,
                    (SELECT model_used FROM messages WHERE session_id = s.id AND model_used IS NOT NULL ORDER BY timestamp DESC LIMIT 1) as last_model
                FROM sessions s
                LEFT JOIN messages m ON s.id = m.session_id
                GROUP BY s.id
                ORDER BY s.updated_at DESC
                LIMIT ?
            """
            rows = conn.execute(query, (limit,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def delete_session(self, session_id: str) -> bool:
        """Delete session and associated messages."""
        conn = _get_connection()
        try:
            with conn:
                conn.execute("DELETE FROM messages_fts WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM episodic_summaries WHERE session_id = ?", (session_id,))
                conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
            return True
        finally:
            conn.close()

    def search_keyword(self, query: str, limit: int = 10) -> List[Dict[str, Any]]:
        """Sparse BM25 full-text search across all message archives via FTS5."""
        conn = _get_connection()
        try:
            # Escape FTS special syntax
            safe_query = "".join(c for c in query if c.isalnum() or c.isspace()).strip()
            if not safe_query:
                return []

            sql = """
                SELECT m.id, m.session_id, m.sender, m.text, m.timestamp, s.title as session_title
                FROM messages_fts f
                JOIN messages m ON f.message_id = m.id
                JOIN sessions s ON m.session_id = s.id
                WHERE messages_fts MATCH ?
                ORDER BY rank
                LIMIT ?
            """
            rows = conn.execute(sql, (f"{safe_query}*", limit)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # =========================================================================
    # TIER 3: PERSISTENT SEMANTIC USER & PROJECT MEMORIES
    # =========================================================================

    def save_user_memory(
        self,
        category: str,
        title: str,
        content: str,
        memory_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Create or update a persistent user memory item (upsert by ID or category+title)."""
        cat = (category or "general").strip().lower()
        t = (title or "General Fact").strip()
        c = (content or "").strip()
        now = _now_iso()

        conn = _get_connection()
        try:
            with conn:
                if memory_id:
                    # Explicit update by ID
                    conn.execute(
                        """
                        UPDATE user_memories
                        SET category = ?, title = ?, content = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (cat, t, c, now, memory_id),
                    )
                    mid = memory_id
                else:
                    # Check for existing memory with matching title in this category (case-insensitive)
                    existing = conn.execute(
                        """
                        SELECT id FROM user_memories
                        WHERE LOWER(category) = LOWER(?) AND LOWER(title) = LOWER(?)
                        LIMIT 1
                        """,
                        (cat, t),
                    ).fetchone()

                    if existing:
                        mid = existing["id"]
                        conn.execute(
                            """
                            UPDATE user_memories
                            SET content = ?, updated_at = ?
                            WHERE id = ?
                            """,
                            (c, now, mid),
                        )
                    else:
                        mid = f"mem-{uuid.uuid4().hex[:12]}"
                        conn.execute(
                            """
                            INSERT INTO user_memories (id, category, title, content, updated_at)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (mid, cat, t, c, now),
                        )

            return {
                "id": mid,
                "category": cat,
                "title": t,
                "content": c,
                "updated_at": now,
            }
        finally:
            conn.close()

    def get_all_user_memories(self, category: Optional[str] = None) -> List[Dict[str, Any]]:
        """Retrieve all persistent user memories, optionally filtered by category."""
        conn = _get_connection()
        try:
            if category and category.lower() != "all":
                sql = """
                    SELECT id, category, title, content, updated_at
                    FROM user_memories
                    WHERE LOWER(category) = LOWER(?)
                    ORDER BY updated_at DESC
                """
                rows = conn.execute(sql, (category.strip(),)).fetchall()
            else:
                sql = """
                    SELECT id, category, title, content, updated_at
                    FROM user_memories
                    ORDER BY updated_at DESC
                """
                rows = conn.execute(sql).fetchall()

            return [dict(r) for r in rows]
        finally:
            conn.close()

    def delete_user_memory(self, memory_id: str) -> bool:
        """Remove a persistent user memory item by ID."""
        conn = _get_connection()
        try:
            with conn:
                cursor = conn.execute("DELETE FROM user_memories WHERE id = ?", (memory_id,))
                return cursor.rowcount > 0
        finally:
            conn.close()

    def get_formatted_memory_context(self, limit: int = 12) -> str:
        """Format active user and project memories into a clean Markdown block for LLM prompt injection."""
        memories = self.get_all_user_memories()
        if not memories:
            return ""

        selected = memories[:limit]
        lines = ["### Persistent User & Project Memories:"]
        for m in selected:
            cat_label = m.get("category", "General").title()
            title = m.get("title", "")
            content = m.get("content", "").replace("\n", " ").strip()
            lines.append(f"- [{cat_label}] {title}: {content}")

        return "\n".join(lines)

    # =========================================================================
    # PENDING MULTI-TURN ACTIONS (CONFIRMATION & DISAMBIGUATION STATE)
    # =========================================================================

    def _ensure_pending_table(self, conn: sqlite3.Connection) -> None:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pending_actions (
                session_id TEXT PRIMARY KEY,
                tool_name TEXT NOT NULL,
                arguments_json TEXT NOT NULL,
                stage TEXT NOT NULL,
                candidates_json TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)

    def save_pending_action(
        self,
        session_id: str,
        tool_name: str,
        arguments: Dict[str, Any],
        stage: str,
        candidates: Optional[List[Dict[str, Any]]] = None,
        ttl_seconds: int = 300,
    ) -> None:
        """Persist a pending confirmation or candidate-selection gate for a session."""
        from datetime import timedelta

        now_dt = datetime.now(timezone.utc)
        expires_dt = now_dt + timedelta(seconds=max(30, ttl_seconds))
        conn = _get_connection()
        try:
            with conn:
                self._ensure_pending_table(conn)
                conn.execute(
                    """
                    INSERT INTO pending_actions (session_id, tool_name, arguments_json, stage, candidates_json, expires_at, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        tool_name = excluded.tool_name,
                        arguments_json = excluded.arguments_json,
                        stage = excluded.stage,
                        candidates_json = excluded.candidates_json,
                        expires_at = excluded.expires_at,
                        created_at = excluded.created_at
                    """,
                    (
                        session_id,
                        tool_name,
                        json.dumps(arguments or {}),
                        stage,
                        json.dumps(candidates or []),
                        expires_dt.isoformat(),
                        now_dt.isoformat(),
                    ),
                )
        finally:
            conn.close()

    def get_pending_action(self, session_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve active pending action for session_id, clearing expired entries."""
        conn = _get_connection()
        try:
            self._ensure_pending_table(conn)
            row = conn.execute(
                "SELECT * FROM pending_actions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if not row:
                return None

            try:
                expires_dt = datetime.fromisoformat(row["expires_at"])
                if expires_dt.tzinfo is None:
                    expires_dt = expires_dt.replace(tzinfo=timezone.utc)
                now_dt = datetime.now(timezone.utc)
                if now_dt > expires_dt:
                    with conn:
                        conn.execute("DELETE FROM pending_actions WHERE session_id = ?", (session_id,))
                    return None
                remaining_seconds = max(1, int((expires_dt - now_dt).total_seconds()))
            except Exception:
                remaining_seconds = 300

            return {
                "session_id": row["session_id"],
                "tool_name": row["tool_name"],
                "arguments": json.loads(row["arguments_json"] or "{}"),
                "stage": row["stage"],
                "candidates": json.loads(row["candidates_json"] or "[]"),
                "expires_at": row["expires_at"],
                "created_at": row["created_at"],
                "remaining_seconds": remaining_seconds,
            }
        finally:
            conn.close()

    def clear_pending_action(self, session_id: str) -> None:
        """Delete any pending action for a session."""
        conn = _get_connection()
        try:
            with conn:
                self._ensure_pending_table(conn)
                conn.execute("DELETE FROM pending_actions WHERE session_id = ?", (session_id,))
        finally:
            conn.close()

    # =========================================================================
    # ENROLLED KNOWN FACES & SOCIAL MEMORY LOOKUP
    # =========================================================================

    def _ensure_known_faces_table(self, conn: sqlite3.Connection) -> None:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS known_faces (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                relationship TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                embedding_blob BLOB NOT NULL,
                thumbnail_b64 TEXT NOT NULL DEFAULT '',
                last_emotion TEXT NOT NULL DEFAULT 'neutral',
                last_seen_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
        """)

    def upsert_known_face(
        self,
        *,
        name: str,
        relationship: str = "",
        notes: str = "",
        embedding_blob: bytes,
        thumbnail_b64: str = "",
    ) -> Dict[str, Any]:
        """Enroll or update a recognized person's face embedding and sync to persistent relationship memory."""
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Person name cannot be empty.")
        clean_rel = (relationship or "").strip()
        clean_notes = (notes or "").strip()
        now = _now_iso()

        conn = _get_connection()
        try:
            with conn:
                self._ensure_known_faces_table(conn)
                existing = conn.execute(
                    "SELECT id FROM known_faces WHERE LOWER(name) = LOWER(?) LIMIT 1",
                    (clean_name,),
                ).fetchone()
                if existing:
                    fid = existing["id"]
                    conn.execute(
                        """
                        UPDATE known_faces
                        SET name = ?, relationship = ?, notes = ?, embedding_blob = ?,
                            thumbnail_b64 = CASE WHEN ? != '' THEN ? ELSE thumbnail_b64 END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            clean_name,
                            clean_rel,
                            clean_notes,
                            sqlite3.Binary(embedding_blob),
                            thumbnail_b64,
                            thumbnail_b64,
                            now,
                            fid,
                        ),
                    )
                else:
                    fid = f"face-{uuid.uuid4().hex[:12]}"
                    conn.execute(
                        """
                        INSERT INTO known_faces (
                            id, name, relationship, notes, embedding_blob, thumbnail_b64,
                            last_emotion, last_seen_at, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 'neutral', NULL, ?, ?)
                        """,
                        (
                            fid,
                            clean_name,
                            clean_rel,
                            clean_notes,
                            sqlite3.Binary(embedding_blob),
                            thumbnail_b64,
                            now,
                            now,
                        ),
                    )
        finally:
            conn.close()

        mem_parts = [p for p in (clean_rel, clean_notes) if p]
        if mem_parts:
            self.save_user_memory(
                category="relationship",
                title=clean_name,
                content=" — ".join(mem_parts),
            )

        return {
            "id": fid,
            "name": clean_name,
            "relationship": clean_rel,
            "notes": clean_notes,
            "thumbnail_b64": thumbnail_b64,
            "last_emotion": "neutral",
            "last_seen_at": None,
            "updated_at": now,
        }

    def list_known_faces(self, include_blobs: bool = False) -> List[Dict[str, Any]]:
        """List enrolled faces; omit raw 2 KB float32 vectors for UI responses unless requested."""
        conn = _get_connection()
        try:
            self._ensure_known_faces_table(conn)
            cols = (
                "id, name, relationship, notes, embedding_blob, thumbnail_b64, last_emotion, last_seen_at, created_at, updated_at"
                if include_blobs
                else "id, name, relationship, notes, thumbnail_b64, last_emotion, last_seen_at, created_at, updated_at"
            )
            rows = conn.execute(
                f"SELECT {cols} FROM known_faces ORDER BY COALESCE(last_seen_at, updated_at) DESC"
            ).fetchall()
            result: List[Dict[str, Any]] = []
            for r in rows:
                item = dict(r)
                if include_blobs and isinstance(item.get("embedding_blob"), memoryview):
                    item["embedding_blob"] = bytes(item["embedding_blob"])
                result.append(item)
            return result
        finally:
            conn.close()

    def update_known_face_observation(self, face_id: str, emotion: str) -> None:
        now = _now_iso()
        conn = _get_connection()
        try:
            with conn:
                self._ensure_known_faces_table(conn)
                conn.execute(
                    """
                    UPDATE known_faces
                    SET last_emotion = ?, last_seen_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    ((emotion or "neutral").strip().lower(), now, now, face_id),
                )
        finally:
            conn.close()

    def update_known_face_profile(
        self,
        face_id: str,
        *,
        name: Optional[str] = None,
        relationship: Optional[str] = None,
        notes: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        conn = _get_connection()
        try:
            self._ensure_known_faces_table(conn)
            row = conn.execute("SELECT * FROM known_faces WHERE id = ?", (face_id,)).fetchone()
            if not row:
                return None
            new_name = (name if name is not None else row["name"]).strip() or row["name"]
            new_rel = (relationship if relationship is not None else row["relationship"]).strip()
            new_notes = (notes if notes is not None else row["notes"]).strip()
            now = _now_iso()
            with conn:
                conn.execute(
                    """
                    UPDATE known_faces
                    SET name = ?, relationship = ?, notes = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_name, new_rel, new_notes, now, face_id),
                )
        finally:
            conn.close()

        mem_parts = [p for p in (new_rel, new_notes) if p]
        if mem_parts:
            self.save_user_memory("relationship", new_name, " — ".join(mem_parts))

        return {
            "id": face_id,
            "name": new_name,
            "relationship": new_rel,
            "notes": new_notes,
            "thumbnail_b64": row["thumbnail_b64"],
            "last_emotion": row["last_emotion"],
            "last_seen_at": row["last_seen_at"],
            "updated_at": now,
        }

    def delete_known_face(self, face_id: str) -> bool:
        conn = _get_connection()
        try:
            with conn:
                self._ensure_known_faces_table(conn)
                cur = conn.execute("DELETE FROM known_faces WHERE id = ?", (face_id,))
                return cur.rowcount > 0
        finally:
            conn.close()

    def get_person_summary(self, person_name: str, msg_limit: int = 6) -> Dict[str, Any]:
        """Gather enrolled profile, persistent relationship memories, and FTS5 chat mentions for a person."""
        target = (person_name or "").strip()
        if not target:
            return {"name": "", "profile": None, "memories": [], "chat_mentions": []}

        conn = _get_connection()
        try:
            self._ensure_known_faces_table(conn)
            like_pat = f"%{target}%"
            profile_row = conn.execute(
                """
                SELECT id, name, relationship, notes, last_emotion, last_seen_at, updated_at
                FROM known_faces
                WHERE LOWER(name) = LOWER(?) OR LOWER(name) LIKE LOWER(?)
                ORDER BY CASE WHEN LOWER(name) = LOWER(?) THEN 0 ELSE 1 END, updated_at DESC
                LIMIT 1
                """,
                (target, like_pat, target),
            ).fetchone()

            mem_rows = conn.execute(
                """
                SELECT id, category, title, content, updated_at
                FROM user_memories
                WHERE LOWER(title) LIKE LOWER(?) OR LOWER(content) LIKE LOWER(?)
                ORDER BY updated_at DESC
                LIMIT 6
                """,
                (like_pat, like_pat),
            ).fetchall()
        finally:
            conn.close()

        mentions = self.search_keyword(target, limit=msg_limit)
        return {
            "name": profile_row["name"] if profile_row else target,
            "profile": dict(profile_row) if profile_row else None,
            "memories": [dict(r) for r in mem_rows],
            "chat_mentions": mentions,
        }


# Global Singleton Instance
hybrid_memory = HybridMemoryManager()
