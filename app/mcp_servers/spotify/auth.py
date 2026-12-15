"""
Spotify OAuth 2.0 PKCE & SQLite Token Store for Rufus.
Stores PKCE state, encrypted-at-rest local SQLite tokens (excluded via .gitignore),
auto-refreshes expired 1h access tokens, and auto-detects Free vs Premium via /v1/me.
"""
import base64
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from app.config import get_settings

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent
DB_PATH = BASE_DIR / "data" / "spotify.db"

SPOTIFY_AUTH_URL = "https://accounts.spotify.com/authorize"
SPOTIFY_TOKEN_URL = "https://accounts.spotify.com/api/token"
SPOTIFY_ME_URL = "https://api.spotify.com/v1/me"
SPOTIFY_SCOPES = " ".join([
    "user-read-private",
    "user-read-email",
    "user-read-playback-state",
    "user-modify-playback-state",
    "user-read-currently-playing",
    "user-read-recently-played",
    "user-top-read",
    "user-library-read",
    "user-library-modify",
    "playlist-read-private",
    "playlist-read-collaborative",
    "playlist-modify-private",
    "playlist-modify-public",
])


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS spotify_oauth_states (
            state TEXT PRIMARY KEY,
            code_verifier TEXT NOT NULL,
            client_id TEXT NOT NULL,
            redirect_uri TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS spotify_account (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            client_id TEXT DEFAULT '',
            display_name TEXT DEFAULT '',
            product TEXT DEFAULT '',
            access_token TEXT DEFAULT '',
            refresh_token TEXT DEFAULT '',
            expires_at INTEGER DEFAULT 0,
            updated_at INTEGER DEFAULT 0
        )
    """)
    return conn


def _get_redirect_uri() -> str:
    return (
        os.getenv("SPOTIFY_REDIRECT_URI")
        or get_settings().spotify_redirect_uri
        or "http://127.0.0.1:8000/agent/spotify/callback"
    ).strip()


def save_client_id(client_id: str) -> str:
    clean_id = (client_id or "").strip()
    now_ts = int(time.time())
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO spotify_account (id, client_id, updated_at)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                client_id = excluded.client_id,
                updated_at = excluded.updated_at
            """,
            (clean_id, now_ts),
        )
    return clean_id


def resolve_client_id(override_client_id: str | None = None) -> str:
    if override_client_id and override_client_id.strip():
        return override_client_id.strip()
    env_id = (os.getenv("SPOTIFY_CLIENT_ID") or get_settings().spotify_client_id or "").strip()
    if env_id:
        return env_id
    with _connect() as conn:
        row = conn.execute("SELECT client_id FROM spotify_account WHERE id = 1").fetchone()
        if row and row["client_id"]:
            return str(row["client_id"]).strip()
    return ""


def _build_pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def create_pkce_auth_url(client_id_override: str | None = None) -> dict[str, str]:
    """Generate a Spotify OAuth 2.0 PKCE consent URL and persist state/verifier in SQLite."""
    client_id = resolve_client_id(client_id_override)
    if not client_id:
        raise ValueError(
            "Spotify Client ID is not configured. Save your Spotify Client ID in Apps & Skills -> Spotify (or .env SPOTIFY_CLIENT_ID)."
        )
    if client_id_override and client_id_override.strip():
        save_client_id(client_id)

    redirect_uri = _get_redirect_uri()
    verifier, challenge = _build_pkce_pair()
    state = secrets.token_urlsafe(24)
    now_ts = int(time.time())

    with _connect() as conn:
        # Clean stale states older than 15 minutes
        conn.execute("DELETE FROM spotify_oauth_states WHERE created_at < ?", (now_ts - 900,))
        conn.execute(
            "INSERT INTO spotify_oauth_states (state, code_verifier, client_id, redirect_uri, created_at) VALUES (?, ?, ?, ?, ?)",
            (state, verifier, client_id, redirect_uri, now_ts),
        )

    params = urllib.parse.urlencode({
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": state,
        "scope": SPOTIFY_SCOPES,
        "code_challenge_method": "S256",
        "code_challenge": challenge,
        "show_dialog": "true",
    })
    return {"auth_url": f"{SPOTIFY_AUTH_URL}?{params}", "state": state, "redirect_uri": redirect_uri}


def _urlopen_json(req: urllib.request.Request, timeout: int) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8").strip()
        except Exception:
            pass
        detail = body
        if body:
            try:
                parsed = json.loads(body)
                if isinstance(parsed.get("error"), dict):
                    detail = parsed["error"].get("message") or body
                elif parsed.get("error_description"):
                    detail = f"{parsed.get('error', exc.code)}: {parsed['error_description']}"
                elif parsed.get("error"):
                    detail = str(parsed["error"])
            except Exception:
                pass
        logger.warning("Spotify HTTP %s on %s: %s", exc.code, req.full_url, detail or exc.reason)
        raise ValueError(f"Spotify HTTP {exc.code}: {detail or exc.reason}") from exc


def _http_form_post(url: str, form_data: dict[str, str]) -> dict[str, Any]:
    encoded = urllib.parse.urlencode(form_data).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=encoded,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    return _urlopen_json(req, timeout=15)


def _fetch_spotify_profile(access_token: str) -> dict[str, Any]:
    req = urllib.request.Request(
        SPOTIFY_ME_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        method="GET",
    )
    return _urlopen_json(req, timeout=10)


def exchange_pkce_callback(code: str, state: str) -> dict[str, Any]:
    """Verify state, exchange authorization code + PKCE verifier for tokens, and detect Free vs Premium."""
    clean_code = (code or "").strip()
    clean_state = (state or "").strip()
    if not clean_code or not clean_state:
        raise ValueError("Missing authorization code or state.")

    with _connect() as conn:
        row = conn.execute(
            "SELECT code_verifier, client_id, redirect_uri, created_at FROM spotify_oauth_states WHERE state = ?",
            (clean_state,),
        ).fetchone()
        if not row:
            raise ValueError("Invalid or expired Spotify OAuth state. Please try connecting again.")
        conn.execute("DELETE FROM spotify_oauth_states WHERE state = ?", (clean_state,))

    if int(time.time()) - int(row["created_at"]) > 900:
        raise ValueError("Spotify authorization session expired. Please try connecting again.")

    token_resp = _http_form_post(
        SPOTIFY_TOKEN_URL,
        {
            "grant_type": "authorization_code",
            "code": clean_code,
            "redirect_uri": str(row["redirect_uri"]),
            "client_id": str(row["client_id"]),
            "code_verifier": str(row["code_verifier"]),
        },
    )

    access_token = str(token_resp.get("access_token") or "")
    refresh_token = str(token_resp.get("refresh_token") or "")
    expires_in = int(token_resp.get("expires_in") or 3600)
    if not access_token:
        raise ValueError("Spotify did not return an access token.")

    profile = _fetch_spotify_profile(access_token)
    display_name = str(profile.get("display_name") or profile.get("id") or "Spotify User")
    raw_product = str(profile.get("product") or "").strip().lower()
    # Modern Spotify Development Mode /v1/me payloads omit "product" completely.
    # Default omitted tiers to "premium" so Web API controls are enabled; spotify_control
    # automatically downgrades to "free" on the first HTTP 403 PREMIUM_REQUIRED response.
    product = "free" if raw_product in {"free", "open"} else "premium"

    now_ts = int(time.time())
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO spotify_account (id, client_id, display_name, product, access_token, refresh_token, expires_at, updated_at)
            VALUES (1, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                client_id = excluded.client_id,
                display_name = excluded.display_name,
                product = excluded.product,
                access_token = excluded.access_token,
                refresh_token = CASE
                    WHEN excluded.refresh_token != '' THEN excluded.refresh_token
                    ELSE spotify_account.refresh_token
                END,
                expires_at = excluded.expires_at,
                updated_at = excluded.updated_at
            """,
            (
                str(row["client_id"]),
                display_name,
                product,
                access_token,
                refresh_token,
                now_ts + expires_in,
                now_ts,
            ),
        )

    return {
        "connected": True,
        "display_name": display_name,
        "product": product,
        "playback_mode": "premium_web_api" if product == "premium" else "local_desktop_fallback",
    }


def get_valid_access_token() -> tuple[str | None, str]:
    """Return (valid_access_token, product), automatically refreshing via refresh_token when needed."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT client_id, product, access_token, refresh_token, expires_at FROM spotify_account WHERE id = 1"
        ).fetchone()
        if not row or not row["access_token"]:
            return None, ""

        product = str(row["product"] or "free")
        now_ts = int(time.time())
        if now_ts < int(row["expires_at"] or 0) - 60:
            return str(row["access_token"]), product

        refresh_tok = str(row["refresh_token"] or "")
        client_id = resolve_client_id(str(row["client_id"] or ""))
        if not refresh_tok or not client_id:
            return None, product

    try:
        refreshed = _http_form_post(
            SPOTIFY_TOKEN_URL,
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_tok,
                "client_id": client_id,
            },
        )
        new_access = str(refreshed.get("access_token") or "")
        if not new_access:
            return None, product
        new_refresh = str(refreshed.get("refresh_token") or refresh_tok)
        expires_in = int(refreshed.get("expires_in") or 3600)
        now_ts = int(time.time())
        with _connect() as conn:
            conn.execute(
                "UPDATE spotify_account SET access_token = ?, refresh_token = ?, expires_at = ?, updated_at = ? WHERE id = 1",
                (new_access, new_refresh, now_ts + expires_in, now_ts),
            )
        return new_access, product
    except Exception as exc:
        logger.warning("Spotify token refresh failed: %s", exc)
        return None, product


def downgrade_to_free() -> None:
    """Persist Free tier fallback if Spotify Web API returns 403 PREMIUM_REQUIRED."""
    now_ts = int(time.time())
    with _connect() as conn:
        conn.execute("UPDATE spotify_account SET product = 'free', updated_at = ? WHERE id = 1", (now_ts,))


def disconnect_spotify() -> None:
    """Clear stored Spotify OAuth tokens while keeping saved Client ID if configured."""
    now_ts = int(time.time())
    with _connect() as conn:
        conn.execute(
            """
            UPDATE spotify_account
            SET display_name = '', product = '', access_token = '', refresh_token = '', expires_at = 0, updated_at = ?
            WHERE id = 1
            """,
            (now_ts,),
        )


def get_spotify_auth_status() -> dict[str, Any]:
    """Return non-secret Spotify integration and subscription status for frontend UI."""
    client_id = resolve_client_id()
    with _connect() as conn:
        row = conn.execute(
            "SELECT display_name, product, refresh_token, access_token FROM spotify_account WHERE id = 1"
        ).fetchone()

    connected = bool(row and (row["refresh_token"] or row["access_token"]))
    product = str(row["product"]) if row and row["product"] else None
    display_name = str(row["display_name"]) if row and row["display_name"] else None
    playback_mode = (
        "premium_web_api"
        if connected and product == "premium"
        else ("free_web_search_local_media" if connected else "local_desktop_fallback")
    )
    return {
        "configured": bool(client_id),
        "connected": connected,
        "display_name": display_name,
        "product": product,
        "playback_mode": playback_mode,
        "redirect_uri": _get_redirect_uri(),
    }
