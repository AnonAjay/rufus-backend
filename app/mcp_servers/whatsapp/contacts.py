"""
SQLite Contacts Store & Cache for WhatsApp MCP.
Supports exact matching, substring/relationship lookup, fuzzy/phonetic matching,
VCF bulk import, and MRU (Most Recently / Frequently Used) ranking.
"""
import difflib
import logging
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent
DB_PATH = BASE_DIR / "data" / "whatsapp.db"


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def _init_db() -> None:
    """Initialize the contacts table in data/whatsapp.db."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _connect() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS contacts (
                jid TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                notes TEXT DEFAULT '',
                interaction_count INTEGER DEFAULT 1,
                last_interacted_at TEXT NOT NULL
            )
        """)
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(contacts)").fetchall()}
        if "notes" not in cols:
            conn.execute("ALTER TABLE contacts ADD COLUMN notes TEXT DEFAULT ''")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_contacts_name ON contacts(name)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_contacts_phone ON contacts(phone)")


def _normalize_phone(phone: str) -> str:
    clean_phone = re.sub(r"[^\d+]", "", (phone or "").strip())
    if not clean_phone.startswith("+") and len(clean_phone) == 10:
        clean_phone = "+91" + clean_phone
    return clean_phone


def _phonetic_key(text: str) -> str:
    """Normalize common STT phonetic variations (e.g., 'aans' / 'ans' -> 'ans', 'ansh' -> 'ans')."""
    s = re.sub(r"[^a-z]", "", (text or "").lower())
    if not s:
        return ""
    s = s.replace("ph", "f").replace("sh", "s").replace("ch", "c")
    s = re.sub(r"(.)\1+", r"\1", s)
    if len(s) <= 2:
        return s
    return s[0] + re.sub(r"[aeiouh]", "", s[1:])


def _score_contact_match(query: str, name: str, notes: str = "") -> float:
    q = (query or "").strip().lower()
    if not q:
        return 0.0

    q_phon = _phonetic_key(q)
    candidates = [name.lower().strip()]
    candidates.extend(tok for tok in re.split(r"\s+", name.lower().strip()) if tok)
    if notes:
        candidates.extend(tok for tok in re.split(r"[\s,;]+", notes.lower().strip()) if len(tok) >= 3)

    best = 0.0
    for token in candidates:
        raw_ratio = difflib.SequenceMatcher(None, q, token).ratio()
        tok_phon = _phonetic_key(token)
        phon_ratio = difflib.SequenceMatcher(None, q_phon, tok_phon).ratio() if q_phon and tok_phon else 0.0
        score = max(raw_ratio, phon_ratio * 0.96)
        if score > best:
            best = score
    return best


def save_or_update_contact(
    name: str,
    phone: str,
    jid: str | None = None,
    notes: str = "",
) -> dict[str, Any]:
    """Upsert a contact into the SQLite database."""
    _init_db()
    clean_name = (name or "").strip()
    clean_phone = _normalize_phone(phone)
    clean_notes = (notes or "").strip()

    contact_jid = jid or f"{clean_phone.lstrip('+')}@s.whatsapp.net"
    now_iso = datetime.now(timezone.utc).isoformat()

    with _connect() as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT jid, interaction_count, notes FROM contacts WHERE phone = ? OR lower(name) = ?",
            (clean_phone, clean_name.lower()),
        )
        row = cur.fetchone()

        if row:
            target_jid = row["jid"]
            new_count = row["interaction_count"] + 1
            merged_notes = clean_notes or (row["notes"] or "")
            conn.execute(
                "UPDATE contacts SET name = ?, phone = ?, notes = ?, interaction_count = ?, last_interacted_at = ? WHERE jid = ?",
                (clean_name, clean_phone, merged_notes, new_count, now_iso, target_jid),
            )
        else:
            conn.execute(
                "INSERT INTO contacts (jid, name, phone, notes, interaction_count, last_interacted_at) VALUES (?, ?, ?, ?, 1, ?)",
                (contact_jid, clean_name, clean_phone, clean_notes, now_iso),
            )

    return {
        "jid": contact_jid,
        "name": clean_name,
        "phone": clean_phone,
        "notes": clean_notes,
    }


def resolve_contact_candidates(
    query: str,
    max_candidates: int = 5,
    min_fuzzy_score: float = 0.72,
) -> dict[str, Any]:
    """
    Resolve a recipient string into ranked contact candidates.
    Returns {"match_type": "exact" | "multiple" | "fuzzy" | "none", "candidates": [...]}.
    """
    _init_db()
    q = (query or "").strip().lower()
    if not q:
        return {"match_type": "none", "candidates": []}

    digits = re.sub(r"[^\d+]", "", q)
    if len(re.sub(r"[^\d]", "", digits)) >= 10:
        norm_phone = _normalize_phone(digits)
        with _connect() as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT jid, name, phone, COALESCE(notes, '') AS notes, interaction_count, last_interacted_at "
                "FROM contacts WHERE phone = ? OR phone LIKE ? ORDER BY interaction_count DESC LIMIT 1",
                (norm_phone, f"%{re.sub(r'[^0-9]', '', norm_phone)[-10:]}"),
            ).fetchone()
            if row:
                return {"match_type": "exact", "candidates": [dict(row)]}
        return {
            "match_type": "exact",
            "candidates": [
                {
                    "name": query.strip(),
                    "phone": norm_phone,
                    "jid": f"{norm_phone.lstrip('+')}@s.whatsapp.net",
                    "notes": "",
                }
            ],
        }

    with _connect() as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()

        # 1. Exact case-insensitive name match
        cur.execute(
            "SELECT jid, name, phone, COALESCE(notes, '') AS notes, interaction_count, last_interacted_at "
            "FROM contacts WHERE lower(name) = ? ORDER BY interaction_count DESC, last_interacted_at DESC",
            (q,),
        )
        exact_rows = [dict(r) for r in cur.fetchall()]
        if len(exact_rows) == 1:
            return {"match_type": "exact", "candidates": exact_rows}
        if len(exact_rows) > 1:
            return {"match_type": "multiple", "candidates": exact_rows[:max_candidates]}

        # 2. Substring / phone / notes match
        cur.execute(
            "SELECT jid, name, phone, COALESCE(notes, '') AS notes, interaction_count, last_interacted_at "
            "FROM contacts WHERE lower(name) LIKE ? OR phone LIKE ? OR lower(COALESCE(notes, '')) LIKE ? "
            "ORDER BY interaction_count DESC, last_interacted_at DESC LIMIT ?",
            (f"%{q}%", f"%{q}%", f"%{q}%", max_candidates),
        )
        sub_rows = [dict(r) for r in cur.fetchall()]
        if len(sub_rows) > 1:
            return {"match_type": "multiple", "candidates": sub_rows}
        if len(sub_rows) == 1:
            row = sub_rows[0]
            name_tokens = set(re.split(r"\s+", row["name"].lower().strip()))
            notes_tokens = set(re.split(r"[\s,;]+", (row.get("notes") or "").lower().strip()))
            if q in name_tokens or q == (row.get("notes") or "").lower().strip() or q in notes_tokens or q in row["phone"]:
                return {"match_type": "exact", "candidates": sub_rows}
            # Mid-word partial match (e.g. STT typo 'ans' inside 'ansh') requires confirmation
            row["match_score"] = round(_score_contact_match(q, row["name"], row.get("notes", "")), 3)
            return {"match_type": "fuzzy", "candidates": sub_rows}

        # 3. Fetch all rows for combined multi-token ('Ansh 210', 'close friend Ansh') & fuzzy matching
        all_rows = cur.execute(
            "SELECT jid, name, phone, COALESCE(notes, '') AS notes, interaction_count, last_interacted_at "
            "FROM contacts ORDER BY interaction_count DESC, last_interacted_at DESC"
        ).fetchall()

    # 3a. Multi-token match across name + phone + notes (e.g., 'Ansh 210', 'close friend Ansh')
    q_tokens = [tok for tok in re.split(r"\s+", q) if tok]
    if len(q_tokens) > 1:
        token_matches = [
            dict(r)
            for r in all_rows
            if all(tok in f"{r['name']} {r['phone']} {r['notes']}".lower() for tok in q_tokens)
        ]
        if len(token_matches) == 1:
            return {"match_type": "exact", "candidates": token_matches}
        if len(token_matches) > 1:
            return {"match_type": "multiple", "candidates": token_matches[:max_candidates]}

    scored: list[tuple[float, int, dict[str, Any]]] = []
    for r in all_rows:
        item = dict(r)
        score = _score_contact_match(q, item["name"], item.get("notes", ""))
        if score >= min_fuzzy_score:
            item["match_score"] = round(score, 3)
            scored.append((score, int(item.get("interaction_count") or 0), item))

    if scored:
        scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return {
            "match_type": "fuzzy",
            "candidates": [t[2] for t in scored[:max_candidates]],
        }

    # 4. Fallback: search 1:1 synced WhatsApp chats (excludes @g.us group chats for DM safety)
    chat_res = _resolve_from_synced_chats(q, max_candidates=max_candidates)
    if chat_res is not None:
        return chat_res

    return {"match_type": "none", "candidates": []}


def _resolve_from_synced_chats(q: str, max_candidates: int = 5) -> dict[str, Any] | None:
    """Resolve 1:1 contacts directly from Go-synced `chats` table if present."""
    try:
        with _connect() as conn:
            has_chats = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chats' LIMIT 1"
            ).fetchone()
            if not has_chats:
                return None

            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT jid, name FROM chats "
                "WHERE jid LIKE '%@s.whatsapp.net' AND name IS NOT NULL AND trim(name) != '' "
                "AND (lower(name) LIKE ? OR jid LIKE ?) "
                "ORDER BY last_message_time DESC LIMIT ?",
                (f"%{q}%", f"%{q}%", max_candidates),
            ).fetchall()
            if not rows:
                return None

            candidates = []
            for r in rows:
                jid = str(r["jid"])
                user_part = jid.split("@", 1)[0]
                phone = f"+{user_part}" if user_part.isdigit() else user_part
                candidates.append({
                    "jid": jid,
                    "name": str(r["name"]),
                    "phone": phone,
                    "notes": "synced WhatsApp chat",
                })

            exact_hits = [c for c in candidates if c["name"].lower().strip() == q]
            if len(exact_hits) == 1:
                return {"match_type": "exact", "candidates": exact_hits}
            if len(exact_hits) > 1:
                return {"match_type": "multiple", "candidates": exact_hits[:max_candidates]}
            if len(candidates) == 1:
                c = candidates[0]
                tokens = set(re.split(r"\s+", c["name"].lower().strip()))
                if q in tokens:
                    return {"match_type": "exact", "candidates": candidates}
                return {"match_type": "fuzzy", "candidates": candidates}
            return {"match_type": "multiple", "candidates": candidates}
    except Exception as exc:
        logger.debug("Synced chats lookup note: %s", exc)
        return None


def resolve_best_contact(query: str) -> dict[str, Any] | None:
    """Resolve an unambiguous contact by name or phone and bump MRU interaction."""
    res = resolve_contact_candidates(query)
    if res["match_type"] == "exact" and res["candidates"]:
        best = res["candidates"][0]
        if "interaction_count" in best:
            bump_interaction(best["jid"])
        return best
    return None


def bump_interaction(jid: str) -> None:
    """Increment interaction count and update last_interacted_at (MRU ranking)."""
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        with _connect() as conn:
            conn.execute(
                "UPDATE contacts SET interaction_count = interaction_count + 1, last_interacted_at = ? WHERE jid = ?",
                (now_iso, jid),
            )
    except Exception as exc:
        logger.warning("Failed to bump contact interaction count: %s", exc)


# Keep private alias for internal/legacy callers
_bump_interaction = bump_interaction


def import_contacts_vcf(vcf_text: str) -> dict[str, int]:
    """Bulk-import contacts from standard vCard (.vcf) content into SQLite."""
    imported = 0
    skipped = 0
    cards = re.split(r"END:VCARD", vcf_text or "", flags=re.IGNORECASE)
    for card in cards:
        if "BEGIN:VCARD" not in card.upper():
            continue
        fn_match = re.search(r"^FN(?:;[^:]*)?:(.+)$", card, flags=re.MULTILINE | re.IGNORECASE)
        n_match = re.search(r"^N(?:;[^:]*)?:([^;\r\n]+)", card, flags=re.MULTILINE | re.IGNORECASE)
        tel_match = re.search(r"^TEL(?:;[^:]*)?:(.+)$", card, flags=re.MULTILINE | re.IGNORECASE)
        name = (fn_match.group(1) if fn_match else (n_match.group(1) if n_match else "")).strip()
        phone = tel_match.group(1).strip() if tel_match else ""
        digits = re.sub(r"[^\d]", "", phone)
        if not name or len(digits) < 7:
            skipped += 1
            continue
        save_or_update_contact(name=name, phone=phone)
        imported += 1
    return {"imported": imported, "skipped": skipped}


def get_top_contact_names(limit: int = 25) -> list[str]:
    """Return top MRU contact names for lightweight STT vocabulary priming."""
    try:
        if not DB_PATH.exists():
            return []
        with _connect() as conn:
            rows = conn.execute(
                "SELECT name FROM contacts ORDER BY interaction_count DESC, last_interacted_at DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
            return [str(r[0]).strip() for r in rows if r[0]]
    except Exception:
        return []


def list_all_contacts(limit: int = 50) -> list[dict[str, Any]]:
    """Return all stored contacts sorted by recency and frequency."""
    _init_db()
    with _connect() as conn:
        conn.row_factory = sqlite3.Row
        cur = conn.cursor()
        cur.execute(
            "SELECT jid, name, phone, COALESCE(notes, '') AS notes, interaction_count, last_interacted_at "
            "FROM contacts ORDER BY interaction_count DESC, last_interacted_at DESC LIMIT ?",
            (limit,),
        )
        return [dict(r) for r in cur.fetchall()]
