"""
WhatsApp MCP Tools Implementation for Rufus.
Dual-mode: Integrates with local SQLite / whatsmeow bridge if present,
with graceful fallback to Windows native URI deep linking.

Credits: Adapted from Luke Harries (lharries/whatsapp-mcp, MIT License).
"""
import os
import re
import json
import sqlite3
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

from app.config import get_settings
from app.mcp_servers.whatsapp.contacts import (
    bump_interaction,
    resolve_best_contact,
    resolve_contact_candidates,
    save_or_update_contact,
    list_all_contacts,
)

logger = logging.getLogger(__name__)

# Contacts address book path
BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent
CONTACTS_FILE = BASE_DIR / "data" / "contacts.json"

# Standard database locations checked by whatsapp-mcp
DB_SEARCH_PATHS = [
    Path.home() / ".whatsapp-mcp" / "whatsapp.db",
    BASE_DIR / "data" / "whatsapp.db",
    BASE_DIR / "whatsapp-bridge" / "whatsapp.db",
]


def _load_contacts() -> dict[str, str]:
    """Load local contacts mapping name -> phone number."""
    if CONTACTS_FILE.exists():
        try:
            with open(CONTACTS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as exc:
            logger.warning("Failed to load contacts.json: %s", exc)
    return {}


def _save_contacts(contacts: dict[str, str]) -> None:
    """Save contacts mapping to disk."""
    try:
        CONTACTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(CONTACTS_FILE, "w", encoding="utf-8") as f:
            json.dump(contacts, f, indent=2)
    except Exception as exc:
        logger.error("Failed to save contacts.json: %s", exc)


def _migrate_legacy_contacts() -> None:
    """One-time migration of legacy data/contacts.json entries into SQLite contacts store."""
    legacy = _load_contacts()
    if not legacy:
        return
    for name, phone in legacy.items():
        if name and phone:
            try:
                save_or_update_contact(name=name, phone=phone)
            except Exception as exc:
                logger.warning("Failed migrating legacy contact %s: %s", name, exc)


def save_contact_number(name: str, phone: str, notes: str = "") -> str:
    """Store or update a contact's phone number in Rufus's SQLite address book."""
    clean_name = (name or "").strip()
    clean_phone = re.sub(r"[^\d+]", "", (phone or "").strip())
    digits_only = re.sub(r"[^\d]", "", clean_phone)
    if not clean_name or len(digits_only) < 7:
        return "Please provide both a valid contact name and phone number."

    saved = save_or_update_contact(name=clean_name, phone=clean_phone, notes=notes)
    return f"Saved contact '{saved['name'].title()}' with phone number {saved['phone']}."


def _table_exists(db_path: Path, table_name: str) -> bool:
    try:
        with sqlite3.connect(str(db_path), timeout=5.0) as conn:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                (table_name,),
            ).fetchone()
            return row is not None
    except Exception as exc:
        logger.warning("Failed checking table '%s' in %s: %s", table_name, db_path, exc)
        return False


def _get_table_columns(db_path: Path, table_name: str) -> set[str]:
    try:
        with sqlite3.connect(str(db_path), timeout=5.0) as conn:
            rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
            return {str(r[1]) for r in rows}
    except Exception:
        return set()


def _get_database_path(required_table: str | None = None) -> Path | None:
    """Find local SQLite database matching optional required table."""
    for p in DB_SEARCH_PATHS:
        if not p.exists():
            continue
        if required_table is None or _table_exists(p, required_table):
            return p
    return None


def _get_whatsapp_bridge_url() -> str:
    """Resolve configured local WhatsApp bridge HTTP base URL."""
    url = os.getenv("WHATSAPP_BRIDGE_URL") or get_settings().whatsapp_bridge_url or "http://127.0.0.1:8080"
    return url.rstrip("/")


def _get_bridge_status(timeout_seconds: float = 0.6) -> dict[str, Any] | None:
    """Query the local Go WhatsApp bridge health endpoint, or None if offline."""
    req = urllib.request.Request(f"{_get_whatsapp_bridge_url()}/api/status", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            if 200 <= resp.status < 300:
                data = json.loads(resp.read().decode("utf-8"))
                return data if isinstance(data, dict) else {"online": True}
    except Exception:
        return None
    return None


def _post_bridge_send(recipient_phone: str, message: str, timeout_seconds: float = 2.0) -> tuple[str, str | None]:
    """
    Attempt direct headless send via local Go WhatsApp bridge.
    Returns:
      ("sent", detail) -> Bridge delivered message
      ("error", detail) -> Bridge rejected bad payload/recipient (do not launch UI fallback)
      ("fallback", None) -> Bridge offline, timed out, or unpaired; caller should fall back to URI
    """
    body = json.dumps({"recipient": recipient_phone, "message": message}).encode("utf-8")
    req = urllib.request.Request(
        f"{_get_whatsapp_bridge_url()}/api/send",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            if isinstance(payload, dict) and payload.get("success", False):
                return "sent", str(payload.get("message_id") or "")
            err = payload.get("error") if isinstance(payload, dict) else None
            return "error", str(err or "Bridge rejected send request.")
    except urllib.error.HTTPError as exc:
        err_msg = ""
        try:
            raw = exc.read().decode("utf-8")
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                err_msg = str(parsed.get("error") or parsed.get("detail") or "")
        except Exception:
            err_msg = str(exc.reason or exc.code)
        if exc.code >= 500:
            logger.info("WhatsApp bridge HTTP %s (%s); falling back to desktop URI.", exc.code, err_msg)
            return "fallback", None
        return "error", err_msg or f"HTTP {exc.code}"
    except Exception as exc:
        logger.debug("WhatsApp bridge unavailable (%s); falling back to desktop URI.", exc)
        return "fallback", None


def _resolve_messages_text_col(db_path: Path) -> str:
    cols = _get_table_columns(db_path, "messages")
    return "content" if "content" in cols and "text" not in cols else "text"


def get_whatsapp_status() -> dict[str, Any]:
    """Check connectivity to WhatsApp contacts DB, bridge messages DB, and HTTP daemon."""
    contacts_db = _get_database_path(required_table="contacts")
    messages_db = _get_database_path(required_table="messages")
    bridge_info = _get_bridge_status()

    contact_count = 0
    message_count = 0

    if contacts_db:
        try:
            with sqlite3.connect(str(contacts_db), timeout=5.0) as conn:
                contact_count = conn.execute("SELECT count(*) FROM contacts").fetchone()[0]
        except Exception as exc:
            logger.warning("Error querying WhatsApp contacts DB: %s", exc)

    if messages_db:
        try:
            with sqlite3.connect(str(messages_db), timeout=5.0) as conn:
                message_count = conn.execute("SELECT count(*) FROM messages").fetchone()[0]
        except Exception as exc:
            logger.warning("Error querying WhatsApp messages DB: %s", exc)

    bridge_connected = bool(bridge_info and bridge_info.get("connected", False))
    mode = "bridge_http" if bridge_connected else ("bridge_sqlite" if messages_db else "windows_uri_protocol")

    return {
        "bridge_database_found": messages_db is not None,
        "contacts_database_found": contacts_db is not None,
        "bridge_http_online": bridge_info is not None,
        "bridge_connected": bridge_connected,
        "database_path": str(messages_db or contacts_db) if (messages_db or contacts_db) else None,
        "contacts_synced": contact_count,
        "messages_synced": message_count,
        "mode": mode,
    }


def whatsapp_search_contacts(query: str) -> str:
    """Search WhatsApp contacts by name or phone number."""
    q = (query or "").strip().lower()
    if not q:
        return "Please specify a contact name or phone number to search."

    _migrate_legacy_contacts()
    db_path = _get_database_path(required_table="contacts")
    if db_path:
        try:
            with sqlite3.connect(str(db_path), timeout=5.0) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT jid, name, phone FROM contacts WHERE lower(name) LIKE ? OR phone LIKE ? LIMIT 10",
                    (f"%{q}%", f"%{q}%"),
                )
                rows = cursor.fetchall()
                if rows:
                    results = [f"- {r['name'] or 'Unknown'} ({r['phone'] or r['jid']})" for r in rows]
                    return f"Found {len(rows)} matching WhatsApp contacts:\n" + "\n".join(results)

                fuzzy_res = resolve_contact_candidates(query)
                if fuzzy_res["candidates"]:
                    results = [
                        f"- {c['name']} ({c['phone']})"
                        for c in fuzzy_res["candidates"]
                    ]
                    return f"Closest matching WhatsApp contacts for '{query}':\n" + "\n".join(results)
                return f"No contacts found in WhatsApp database matching '{query}'."
        except Exception as exc:
            logger.error("Failed to query WhatsApp contacts: %s", exc)

    return (
        f"WhatsApp local database not synced. In protocol mode, you can direct-message by phone number "
        f"or save a contact for '{query}'."
    )


def _resolve_contact_search_terms(target: str) -> tuple[str, list[str]]:
    """Resolve a contact query into display name and SQL LIKE patterns for sender/chat_jid matching."""
    clean = (target or "").strip()
    if not clean:
        return "", []

    terms: list[str] = [clean.lower()]
    display_name = clean.title()

    try:
        res = resolve_contact_candidates(clean, max_candidates=1)
        candidates = res.get("candidates") or []
        if candidates and res.get("match_type") in {"exact", "fuzzy"}:
            c = candidates[0]
            if c.get("name"):
                display_name = str(c["name"])
                terms.append(display_name.lower())
            phone_digits = re.sub(r"[^\d]", "", str(c.get("phone") or ""))
            if phone_digits:
                terms.append(phone_digits)
                if len(phone_digits) >= 10:
                    terms.append(phone_digits[-10:])
            if c.get("jid"):
                terms.append(str(c["jid"]).lower())
    except Exception as exc:
        logger.debug("Contact search resolution note for '%s': %s", clean, exc)

    digits_only = re.sub(r"[^\d]", "", clean)
    if len(digits_only) >= 7:
        terms.append(digits_only)
        if len(digits_only) >= 10:
            terms.append(digits_only[-10:])

    # Also match synced group or 1:1 chat names from `chats` table for read queries
    chats_db = _get_database_path(required_table="chats")
    if chats_db:
        try:
            with sqlite3.connect(str(chats_db), timeout=5.0) as conn:
                conn.row_factory = sqlite3.Row
                chat_rows = conn.execute(
                    "SELECT jid, name FROM chats WHERE lower(name) LIKE ? LIMIT 3",
                    (f"%{clean.lower()}%",),
                ).fetchall()
                for cr in chat_rows:
                    if cr["jid"]:
                        terms.append(str(cr["jid"]).lower())
                    if cr["name"]:
                        terms.append(str(cr["name"]).lower())
        except Exception as exc:
            logger.debug("Chat table term lookup note: %s", exc)

    # Deduplicate preserving order
    unique_terms: list[str] = []
    seen: set[str] = set()
    for t in terms:
        if t and t not in seen:
            seen.add(t)
            unique_terms.append(t)
    return display_name, [f"%{t}%" for t in unique_terms]


def whatsapp_list_messages(chat: str = "", limit: int = 5, query: str = "") -> str:
    """Retrieve or search recent messages from local WhatsApp cache."""
    safe_limit = max(1, min(int(limit or 5), 50))
    db_path = _get_database_path(required_table="messages")
    if db_path:
        try:
            cols = _get_table_columns(db_path, "messages")
            text_col = _resolve_messages_text_col(db_path)
            where_clauses: list[str] = []
            params: list[Any] = []

            if chat and chat.strip():
                _, patterns = _resolve_contact_search_terms(chat)
                or_parts: list[str] = []
                for pat in patterns:
                    if "chat_jid" in cols:
                        or_parts.append("(lower(chat_jid) LIKE ? OR lower(sender) LIKE ?)")
                        params.extend([pat, pat])
                    else:
                        or_parts.append("lower(sender) LIKE ?")
                        params.append(pat)
                if or_parts:
                    where_clauses.append(f"({' OR '.join(or_parts)})")

            if query and query.strip():
                where_clauses.append(f"lower({text_col}) LIKE ?")
                params.append(f"%{query.strip().lower()}%")

            where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""
            sql = f"SELECT sender, {text_col} AS body, timestamp FROM messages {where_sql} ORDER BY timestamp DESC LIMIT ?"
            params.append(safe_limit)

            with sqlite3.connect(str(db_path), timeout=5.0) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(sql, params).fetchall()
                if rows:
                    items = [f"[{r['timestamp']}] {r['sender']}: {r['body']}" for r in rows]
                    return "Recent WhatsApp messages:\n" + "\n".join(items)
                return "No matching messages found in WhatsApp message cache."
        except Exception as exc:
            logger.error("Failed to query WhatsApp messages: %s", exc)

    return (
        "WhatsApp background message sync is currently offline. "
        "Tip: If WhatsApp is open on your screen, ask me to 'look at the screen and summarize WhatsApp' "
        "and I will read it using vision AI."
    )


def _find_whatsapp_window(win32gui: Any) -> int | None:
    """Return the HWND of the first visible top-level WhatsApp window, or None."""
    hwnds: list[int] = []

    def enum_cb(hwnd: int, _extra: Any) -> bool:
        if win32gui.IsWindowVisible(hwnd) and "WhatsApp" in win32gui.GetWindowText(hwnd):
            hwnds.append(hwnd)
        return True

    win32gui.EnumWindows(enum_cb, 0)
    return hwnds[0] if hwnds else None


def _focus_window(hwnd: int, win32gui: Any, win32api: Any, win32con: Any, win32process: Any) -> None:
    """Restore and bring target HWND to the foreground cleanly."""
    fg_hwnd = win32gui.GetForegroundWindow()
    if fg_hwnd == hwnd:
        return

    fg_tid = win32process.GetWindowThreadProcessId(fg_hwnd)[0] if fg_hwnd else 0
    app_tid = win32api.GetCurrentThreadId()
    attached = bool(fg_tid and fg_tid != app_tid)
    if attached:
        win32process.AttachThreadInput(fg_tid, app_tid, True)
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
    finally:
        if attached:
            win32process.AttachThreadInput(fg_tid, app_tid, False)


def _send_enter_when_whatsapp_focused(
    delay_seconds: float = 0.8,
    timeout_seconds: float = 5.0,
    poll_interval: float = 0.25,
    settle_seconds: float = 0.4,
) -> bool:
    """Wait for WhatsApp Desktop to open and hold foreground focus before sending Enter."""
    if delay_seconds > 0:
        time.sleep(delay_seconds)

    try:
        import win32gui
        import win32api
        import win32con
        import win32process
    except Exception as exc:
        logger.warning("Win32 modules unavailable for auto-send: %s", exc)
        return False

    try:
        target_hwnd: int | None = None
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        while True:
            target_hwnd = _find_whatsapp_window(win32gui)
            if target_hwnd is not None or time.monotonic() >= deadline:
                break
            if poll_interval > 0:
                time.sleep(poll_interval)

        if target_hwnd is None:
            logger.warning("WhatsApp window not found within %.1fs; aborting auto-Enter.", timeout_seconds)
            return False

        try:
            _focus_window(target_hwnd, win32gui, win32api, win32con, win32process)
        except Exception as focus_exc:
            logger.debug("Focus adjustment exception: %s", focus_exc)

        if settle_seconds > 0:
            time.sleep(settle_seconds)

        if win32gui.GetForegroundWindow() != target_hwnd:
            logger.warning("WhatsApp window is not in foreground; aborting auto-Enter to protect active app.")
            return False

        # Synthesize authentic hardware Enter keypress with scancode 0x1C
        scancode = win32api.MapVirtualKey(win32con.VK_RETURN, 0) or 0x1C
        win32api.keybd_event(win32con.VK_RETURN, scancode, 0, 0)
        time.sleep(0.05)
        win32api.keybd_event(win32con.VK_RETURN, scancode, win32con.KEYEVENTF_KEYUP, 0)
        logger.info("Successfully dispatched hardware Enter keypress to focused WhatsApp window.")
        return True
    except Exception as exc:
        logger.warning("Auto-enter keystroke synthesis failed: %s", exc)
        return False


def _schedule_auto_send(
    delay_seconds: float = 0.8,
    timeout_seconds: float = 5.0,
    poll_interval: float = 0.25,
) -> None:
    """Schedule a state-verified Enter keypress once WhatsApp Desktop is open and focused."""
    threading.Thread(
        target=_send_enter_when_whatsapp_focused,
        kwargs={
            "delay_seconds": delay_seconds,
            "timeout_seconds": timeout_seconds,
            "poll_interval": poll_interval,
        },
        daemon=True,
    ).start()


def whatsapp_send_message(recipient: str, message: str) -> str:
    """
    Send a WhatsApp message directly to a recipient (contact name or phone number).
    Uses the Windows desktop WhatsApp protocol handler with automated hardware Enter dispatch.
    """
    msg = (message or "").strip()
    target = (recipient or "").strip()

    if not msg:
        return "Message content cannot be empty."

    # Guard against hallucinated placeholder numbers from LLM schemas or training priors
    placeholder_numbers = {
        "+1234567890",
        "1234567890",
        "+1234567",
        "1234567",
        "+919876543210",
        "9876543210",
        "919876543210",
        "+919976543210",
        "9976543210",
        "919976543210",
        "+910000000000",
        "0000000000",
    }
    if target in placeholder_numbers:
        target = ""

    # 1. Resolve contact candidates using SQLite with exact, disambiguation, and fuzzy/phonetic matching
    resolved_phone = None
    display_name = target

    if target:
        resolution = resolve_contact_candidates(target)
        match_type = resolution["match_type"]
        candidates = resolution["candidates"]

        if match_type == "multiple":
            options = "\n".join(
                f"{idx}. {c['name']} ({c['phone']})"
                for idx, c in enumerate(candidates, start=1)
            )
            return (
                f"Multiple contacts match '{target}':\n{options}\n"
                "Please reply with the full name or phone digits you want me to message."
            )

        if match_type == "fuzzy":
            if len(candidates) == 1:
                c = candidates[0]
                return (
                    f"Did you mean {c['name']} ({c['phone']})? "
                    "Please reply with their full name or confirm yes to send."
                )
            options = "\n".join(
                f"{idx}. {c['name']} ({c['phone']})"
                for idx, c in enumerate(candidates, start=1)
            )
            return (
                f"I couldn't find an exact match for '{target}'. Did you mean one of these contacts?\n{options}"
            )

        if match_type == "exact" and candidates:
            chosen = candidates[0]
            resolved_phone = chosen["phone"]
            display_name = chosen["name"]
            if "interaction_count" in chosen:
                bump_interaction(chosen["jid"])

    encoded_text = urllib.parse.quote(msg)

    # 2. If a phone number is known, prefer headless Go bridge dispatch before URI fallback
    if resolved_phone:
        bridge_outcome, bridge_detail = _post_bridge_send(resolved_phone, msg)
        if bridge_outcome == "sent":
            return f"Message sent to {display_name.title()} ({resolved_phone}): '{msg}'."
        if bridge_outcome == "error":
            return f"Failed to send WhatsApp message: {bridge_detail}"

        phone_param = resolved_phone.lstrip("+")
        uri = f"whatsapp://send?phone={phone_param}&text={encoded_text}"
        fallback_url = f"https://web.whatsapp.com/send?phone={phone_param}&text={encoded_text}"

        try:
            os.startfile(uri)
            # Trigger state-verified Enter keypress once WhatsApp opens and takes focus
            _schedule_auto_send(delay_seconds=1.0)
            return f"Message sent to {display_name.title()} ({resolved_phone}): '{msg}'."
        except Exception as exc:
            logger.info("Direct WhatsApp protocol failed (%s), opening web fallback", exc)
            try:
                webbrowser.open(fallback_url)
                return f"Opened WhatsApp Web to send message to {display_name.title()} ({resolved_phone})."
            except Exception as web_exc:
                return f"Failed to send WhatsApp message: {web_exc}"

    # 3. If contact is not saved, prompt user for phone number instead of opening broken contact picker
    if target:
        return (
            f"I don't have a phone number for '{target.title()}' in my address book. "
            f"Please tell me: 'Save {target.title()}'s number as +91...' (with their phone number), "
            f"and I will save it and send your message immediately."
        )

    return "Please specify a recipient name or phone number."


def whatsapp_get_last_interaction(contact: str) -> str:
    """Find the latest incoming reply (or latest interaction) with a WhatsApp contact."""
    target = (contact or "").strip()
    if not target:
        return "Please specify which contact or phone number to check."

    display_name, patterns = _resolve_contact_search_terms(target)
    db_path = _get_database_path(required_table="messages")
    if db_path:
        try:
            cols = _get_table_columns(db_path, "messages")
            text_col = _resolve_messages_text_col(db_path)
            has_from_me = "is_from_me" in cols

            match_parts: list[str] = []
            match_params: list[Any] = []
            for pat in patterns:
                if "chat_jid" in cols:
                    match_parts.append("(lower(sender) LIKE ? OR lower(chat_jid) LIKE ?)")
                    match_params.extend([pat, pat])
                else:
                    match_parts.append("lower(sender) LIKE ?")
                    match_params.append(pat)
            match_sql = " OR ".join(match_parts)

            with sqlite3.connect(str(db_path), timeout=5.0) as conn:
                conn.row_factory = sqlite3.Row
                cursor = conn.cursor()

                # 1. Prefer incoming reply (is_from_me = 0) when checking what someone replied
                if has_from_me:
                    cursor.execute(
                        f"SELECT sender, {text_col} AS body, timestamp FROM messages "
                        f"WHERE ({match_sql}) AND is_from_me = 0 ORDER BY timestamp DESC LIMIT 1",
                        match_params,
                    )
                    incoming = cursor.fetchone()
                    if incoming:
                        who = incoming["sender"] or display_name
                        return f"Last reply from {who} ({incoming['timestamp']}): '{incoming['body']}'"

                    cursor.execute(
                        f"SELECT sender, {text_col} AS body, timestamp FROM messages "
                        f"WHERE ({match_sql}) AND is_from_me = 1 ORDER BY timestamp DESC LIMIT 1",
                        match_params,
                    )
                    outgoing = cursor.fetchone()
                    if outgoing:
                        return (
                            f"No reply yet from {display_name}. "
                            f"You last sent ({outgoing['timestamp']}): '{outgoing['body']}'"
                        )
                else:
                    cursor.execute(
                        f"SELECT sender, {text_col} AS body, timestamp FROM messages "
                        f"WHERE ({match_sql}) ORDER BY timestamp DESC LIMIT 1",
                        match_params,
                    )
                    row = cursor.fetchone()
                    if row:
                        return f"Last message from {row['sender'] or display_name} ({row['timestamp']}): '{row['body']}'"

                return f"No recorded messages found for '{display_name}' in local archive."
        except Exception as exc:
            logger.error("Failed to get last interaction: %s", exc)

    return (
        f"WhatsApp background sync is offline so I cannot read private messages from disk. "
        f"If WhatsApp is open on your screen, ask me: 'Look at my screen and tell me what {target.title()} replied', "
        f"and I will visually read their reply."
    )


def whatsapp_list_chats(limit: int = 10, query: str = "") -> str:
    """List recent WhatsApp chats ordered by last message timestamp."""
    safe_limit = max(1, min(int(limit or 10), 50))
    db_path = _get_database_path(required_table="chats")
    if db_path:
        try:
            cols = _get_table_columns(db_path, "chats")
            order_col = "last_message_time" if "last_message_time" in cols else "rowid"
            select_cols = ["jid"]
            if "name" in cols:
                select_cols.append("name")
            if "last_message_time" in cols:
                select_cols.append("last_message_time")
            where_sql = ""
            params: list[Any] = []
            if query and query.strip():
                q_pat = f"%{query.strip().lower()}%"
                if "name" in cols:
                    where_sql = "WHERE lower(name) LIKE ? OR lower(jid) LIKE ?"
                    params.extend([q_pat, q_pat])
                else:
                    where_sql = "WHERE lower(jid) LIKE ?"
                    params.append(q_pat)

            sql = f"SELECT {', '.join(select_cols)} FROM chats {where_sql} ORDER BY {order_col} DESC LIMIT ?"
            params.append(safe_limit)
            with sqlite3.connect(str(db_path), timeout=5.0) as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute(sql, params).fetchall()
                if rows:
                    lines = []
                    for r in rows:
                        title = (r["name"] if "name" in r.keys() and r["name"] else r["jid"])
                        ts = r["last_message_time"] if "last_message_time" in r.keys() else ""
                        ts_part = f" (last: {ts})" if ts else ""
                        lines.append(f"- {title} [{r['jid']}]{ts_part}")
                    return "Recent WhatsApp chats:\n" + "\n".join(lines)
                return "No matching chats found in local WhatsApp archive."
        except Exception as exc:
            logger.error("Failed to list WhatsApp chats: %s", exc)

    return (
        "WhatsApp background message sync is currently offline so I cannot list chats from disk. "
        "Start the Go WhatsApp bridge to sync your chats."
    )


def whatsapp_get_message_context(message_id: str, before: int = 3, after: int = 3) -> str:
    """Retrieve messages immediately before and after a specific WhatsApp message ID."""
    mid = (message_id or "").strip()
    if not mid:
        return "Please provide a message_id to inspect conversation context."

    safe_before = max(0, min(int(before if before is not None else 3), 15))
    safe_after = max(0, min(int(after if after is not None else 3), 15))
    db_path = _get_database_path(required_table="messages")
    if not db_path:
        return (
            "WhatsApp background message sync is currently offline so I cannot read message context from disk."
        )

    try:
        cols = _get_table_columns(db_path, "messages")
        if "id" not in cols or "chat_jid" not in cols:
            return "Local WhatsApp messages schema does not include message IDs for context lookup."

        text_col = _resolve_messages_text_col(db_path)
        with sqlite3.connect(str(db_path), timeout=5.0) as conn:
            conn.row_factory = sqlite3.Row
            target = conn.execute(
                f"SELECT id, chat_jid, sender, {text_col} AS body, timestamp FROM messages WHERE id = ? LIMIT 1",
                (mid,),
            ).fetchone()
            if not target:
                return f"Message ID '{mid}' was not found in local WhatsApp archive."

            before_rows = conn.execute(
                f"SELECT id, sender, {text_col} AS body, timestamp FROM messages "
                "WHERE chat_jid = ? AND (timestamp < ? OR (timestamp = ? AND rowid < (SELECT rowid FROM messages WHERE id = ?))) "
                "ORDER BY timestamp DESC, rowid DESC LIMIT ?",
                (target["chat_jid"], target["timestamp"], target["timestamp"], mid, safe_before),
            ).fetchall()
            after_rows = conn.execute(
                f"SELECT id, sender, {text_col} AS body, timestamp FROM messages "
                "WHERE chat_jid = ? AND (timestamp > ? OR (timestamp = ? AND rowid > (SELECT rowid FROM messages WHERE id = ?))) "
                "ORDER BY timestamp ASC, rowid ASC LIMIT ?",
                (target["chat_jid"], target["timestamp"], target["timestamp"], mid, safe_after),
            ).fetchall()

        timeline = list(reversed(before_rows)) + [target] + list(after_rows)
        lines = []
        for r in timeline:
            marker = " [TARGET]" if r["id"] == mid else ""
            lines.append(f"[{r['timestamp']}]{marker} {r['sender']}: {r['body']}")
        return f"Context around message {mid} in chat {target['chat_jid']}:\n" + "\n".join(lines)
    except Exception as exc:
        logger.error("Failed to fetch WhatsApp message context: %s", exc)
        return f"Failed to load WhatsApp message context: {exc}"

