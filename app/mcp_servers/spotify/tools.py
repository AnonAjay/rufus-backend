"""
Spotify MCP Tools Implementation for Rufus.
Dual-mode:
- Tier 1 (Spotify Premium OAuth): Direct REST API playback & search via accounts/api.spotify.com.
- Tier 2 (Free / Offline / 403 PREMIUM_REQUIRED): Real Win32 hardware media keys
  (VK_MEDIA_PLAY_PAUSE, VK_MEDIA_NEXT_TRACK, VK_MEDIA_PREV_TRACK) + exact URI/search launch.
"""
from difflib import SequenceMatcher
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from typing import Any

from app.mcp_servers.spotify.auth import downgrade_to_free, get_valid_access_token

logger = logging.getLogger(__name__)

VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3


def _send_media_key(vk_code: int) -> bool:
    """Dispatch a global Windows media hardware keypress without stealing window focus."""
    try:
        import win32api
        import win32con

        win32api.keybd_event(vk_code, 0, 0, 0)
        time.sleep(0.03)
        win32api.keybd_event(vk_code, 0, win32con.KEYEVENTF_KEYUP, 0)
        return True
    except Exception as exc:
        logger.warning("Failed dispatching Win32 media key 0x%X: %s", vk_code, exc)
        return False


def _spotify_api_request(
    method: str,
    path: str,
    token: str,
    json_body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any] | None]:
    url = f"https://api.spotify.com/v1{path}"
    data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8").strip()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raw = ""
        try:
            raw = exc.read().decode("utf-8").strip()
        except Exception:
            pass
        parsed = None
        if raw:
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {"error": {"message": raw}}
        return exc.code, parsed
    except Exception as exc:
        logger.warning("Spotify API %s %s failed: %s", method, path, exc)
        return 599, {"error": {"message": str(exc)}}


_UNWANTED_TRACK_MARKERS = (
    "karaoke",
    "tribute",
    "originally performed",
    "made famous by",
    "instrumental",
    "ringtone",
    "lullaby",
    "8-bit",
    "cover version",
    "orchestra",
    "symphony",
)


def _norm_music_text(text: str) -> str:
    cleaned = re.sub(r"[\(\)\[\]\-\"']+", " ", (text or "").lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def _split_track_and_artist(query: str) -> tuple[str, str]:
    clean = (query or "").strip().strip("\"'")
    match = re.match(r"^(?P<track>.+?)\s+\bby\b\s+(?P<artist>.+)$", clean, flags=re.IGNORECASE)
    if not match:
        return clean, ""
    track_part = match.group("track").strip().strip("\"'")
    artist_part = match.group("artist").strip().strip("\"'")
    return track_part or clean, artist_part


def _score_track_candidate(
    cand: dict[str, Any],
    track_hint: str,
    artist_hint: str,
    raw_query: str,
) -> float:
    cand_name = str(cand.get("name") or "")
    cand_artists = [str(a.get("name") or "") for a in (cand.get("artists") or []) if a.get("name")]
    norm_cand_name = _norm_music_text(cand_name)
    norm_track_hint = _norm_music_text(track_hint)

    title_sim = SequenceMatcher(None, norm_track_hint, norm_cand_name).ratio() if norm_track_hint else 0.0
    score = title_sim * 55.0
    if norm_track_hint and norm_cand_name == norm_track_hint:
        score += 20.0
    elif norm_track_hint and norm_track_hint in norm_cand_name:
        score += 8.0

    if artist_hint:
        norm_artist_hint = _norm_music_text(artist_hint)
        best_artist_sim = max(
            (SequenceMatcher(None, norm_artist_hint, _norm_music_text(a)).ratio() for a in cand_artists),
            default=0.0,
        )
        score += best_artist_sim * 45.0

    score += float(cand.get("popularity") or 0) * 0.2

    raw_lower = (raw_query or "").lower()
    haystack = f"{cand_name} {' '.join(cand_artists)}".lower()
    for marker in _UNWANTED_TRACK_MARKERS:
        if marker in haystack and marker not in raw_lower:
            score -= 100.0

    return score


def _search_track(query: str, token: str) -> dict[str, str] | None:
    track_hint, artist_hint = _split_track_and_artist(query)
    search_queries: list[str] = []
    if artist_hint:
        search_queries.append(f"track:{track_hint} artist:{artist_hint}")
        search_queries.append(f"{track_hint} {artist_hint}")
    else:
        search_queries.append(track_hint)

    candidates: list[dict[str, Any]] = []
    seen_uris: set[str] = set()
    for sq in search_queries:
        encoded = urllib.parse.quote(sq)
        status, data = _spotify_api_request("GET", f"/search?q={encoded}&type=track&limit=5", token)
        if status != 200 or not data:
            continue
        for item in (data.get("tracks") or {}).get("items") or []:
            uri = str(item.get("uri") or "")
            if uri and uri not in seen_uris:
                seen_uris.add(uri)
                candidates.append(item)
        # If structured query returned exact track + artist match with no penalty, avoid extra call
        if candidates and artist_hint and _score_track_candidate(candidates[0], track_hint, artist_hint, query) >= 90.0:
            break

    if not candidates:
        return None

    best = max(candidates, key=lambda c: _score_track_candidate(c, track_hint, artist_hint, query))
    artists = ", ".join(a.get("name", "") for a in (best.get("artists") or []) if a.get("name"))
    return {
        "uri": str(best.get("uri") or ""),
        "name": str(best.get("name") or query),
        "artists": artists or "Unknown Artist",
    }


def _play_via_premium_api(token: str, uris: list[str] | None = None) -> tuple[int, str]:
    body = {"uris": uris} if uris else None
    status, err = _spotify_api_request("PUT", "/me/player/play", token, json_body=body)
    if status in (200, 204):
        return status, "ok"

    err_msg = str(((err or {}).get("error") or {}).get("message") or "").upper()
    if status == 404 or "NO_ACTIVE_DEVICE" in err_msg:
        # Auto-wake desktop Spotify app once so Web API finds an active Connect device
        try:
            os.startfile("spotify:")
            time.sleep(2.0)
            status2, err2 = _spotify_api_request("PUT", "/me/player/play", token, json_body=body)
            if status2 in (200, 204):
                return status2, "ok"
            return status2, str(((err2 or {}).get("error") or {}).get("message") or "No active Spotify device")
        except Exception as exc:
            return 404, str(exc)

    return status, str(((err or {}).get("error") or {}).get("message") or f"HTTP {status}")


def _local_fallback_control(cmd: str, target_query: str, token: str | None = None) -> str:
    if "pause" in cmd or "stop" in cmd:
        if _send_media_key(VK_MEDIA_STOP if "stop" in cmd else VK_MEDIA_PLAY_PAUSE):
            return "Toggled Spotify playback pause via system media controls."
        return "Unable to send media pause key on this system."

    if "next" in cmd or "skip" in cmd:
        if _send_media_key(VK_MEDIA_NEXT_TRACK):
            return "Skipped to the next track via system media controls."
        return "Unable to send media next-track key on this system."

    if "prev" in cmd or "back" in cmd:
        if _send_media_key(VK_MEDIA_PREV_TRACK):
            return "Returned to the previous track via system media controls."
        return "Unable to send media previous-track key on this system."

    if "volume" in cmd:
        return "Spotify app-specific volume requires a Spotify Premium account; say 'set volume to ...' for master volume."

    if "resume" in cmd or (("play" in cmd or "search" in cmd) and not target_query):
        if _send_media_key(VK_MEDIA_PLAY_PAUSE):
            return "Resumed Spotify playback."
        try:
            os.startfile("spotify:")
            return "Opened Spotify player."
        except Exception:
            webbrowser.open("https://open.spotify.com")
            return "Opened Spotify Web player."

    if target_query:
        # Even Free accounts get exact track lookup via /v1/search if OAuth is connected
        if token:
            track = _search_track(target_query, token)
            if track and track["uri"]:
                try:
                    os.startfile(track["uri"])
                    return f"Opened '{track['name']}' by {track['artists']} in Spotify."
                except Exception:
                    pass

        encoded = urllib.parse.quote(target_query)
        try:
            os.startfile(f"spotify:search:{encoded}")
            return f"Opened Spotify search for '{target_query}'."
        except Exception:
            webbrowser.open(f"https://open.spotify.com/search/{encoded}")
            return f"Opened Spotify web search for '{target_query}'."

    return f"Executed Spotify action: {cmd}"


def spotify_control(command: str, query: str = "") -> str:
    """Control Spotify playback (play, pause, resume, next, previous, search, volume) using Premium API or Free local fallback."""
    cmd = (command or "").strip().lower()
    q = (query or "").strip()
    target_query = q
    if not target_query and ("play" in cmd or "search" in cmd):
        target_query = re.sub(r"\b(play|search|spotify)\b", "", cmd).strip()

    token, product = get_valid_access_token()

    if token and product == "premium":
        if "pause" in cmd or "stop" in cmd:
            status, detail = _spotify_api_request("PUT", "/me/player/pause", token)
            if status in (200, 204):
                return "Spotify playback paused."
            if status == 403:
                downgrade_to_free()
                return _local_fallback_control(cmd, target_query, token=token)
            if status != 404:
                return f"Could not pause Spotify ({detail}); try pausing directly."

        elif "next" in cmd or "skip" in cmd:
            status, detail = _spotify_api_request("POST", "/me/player/next", token)
            if status in (200, 204):
                return "Skipped to the next Spotify track."
            if status == 403:
                downgrade_to_free()
                return _local_fallback_control(cmd, target_query, token=token)

        elif "prev" in cmd or "back" in cmd:
            status, detail = _spotify_api_request("POST", "/me/player/previous", token)
            if status in (200, 204):
                return "Returned to the previous Spotify track."
            if status == 403:
                downgrade_to_free()
                return _local_fallback_control(cmd, target_query, token=token)

        elif "volume" in cmd:
            digits = re.sub(r"[^\d]", "", target_query or cmd)
            if not digits:
                return "Please specify a Spotify volume percentage between 0 and 100."
            pct = max(0, min(100, int(digits)))
            status, detail = _spotify_api_request("PUT", f"/me/player/volume?volume_percent={pct}", token)
            if status in (200, 204):
                return f"Set Spotify playback volume to {pct}%."
            if status == 403:
                downgrade_to_free()
                return _local_fallback_control(cmd, target_query, token=token)

        elif "play" in cmd or "search" in cmd or "resume" in cmd:
            if target_query:
                track = _search_track(target_query, token)
                if track and track["uri"]:
                    status, detail = _play_via_premium_api(token, uris=[track["uri"]])
                    if status in (200, 204):
                        return f"Playing '{track['name']}' by {track['artists']} on Spotify."
                    if status == 403:
                        downgrade_to_free()
                        return _local_fallback_control(cmd, target_query, token=token)
            else:
                status, detail = _play_via_premium_api(token, uris=None)
                if status in (200, 204):
                    return "Resumed Spotify playback."
                if status == 403:
                    downgrade_to_free()
                    return _local_fallback_control(cmd, target_query, token=token)

    return _local_fallback_control(cmd, target_query, token=token)


def spotify_get_current_track() -> str:
    """Check the currently playing song and artist on the connected Spotify account."""
    token, _ = get_valid_access_token()
    if not token:
        return (
            "Spotify account is not connected yet. Connect your Spotify account in Apps & Skills -> Spotify "
            "to inspect the currently playing track."
        )

    status, data = _spotify_api_request("GET", "/me/player/currently-playing", token)
    if status == 204 or not data or not data.get("item"):
        return "Nothing is currently playing on Spotify."
    if status != 200:
        err_msg = ((data.get("error") or {}) if isinstance(data, dict) else {}).get("message", f"HTTP {status}")
        return f"Could not check current Spotify track: {err_msg}"

    item = data["item"]
    title = item.get("name", "Unknown Track")
    artists = ", ".join(a.get("name", "") for a in (item.get("artists") or []) if a.get("name")) or "Unknown Artist"
    state = "Playing" if data.get("is_playing") else "Paused"
    return f"{state}: '{title}' by {artists}."


def _find_playlist(query: str, token: str) -> dict[str, str] | None:
    target = (query or "").strip().lower()
    if not target:
        return None

    status, own_data = _spotify_api_request("GET", "/me/playlists?limit=25", token)
    if status == 200 and own_data:
        for pl in own_data.get("items") or []:
            name = str(pl.get("name") or "")
            if target in name.lower():
                return {
                    "id": str(pl.get("id") or ""),
                    "uri": str(pl.get("uri") or ""),
                    "name": name,
                }

    encoded = urllib.parse.quote(query)
    status, search_data = _spotify_api_request("GET", f"/search?q={encoded}&type=playlist&limit=1", token)
    if status == 200 and search_data:
        items = (search_data.get("playlists") or {}).get("items") or []
        if items and isinstance(items[0], dict):
            pl = items[0]
            return {
                "id": str(pl.get("id") or ""),
                "uri": str(pl.get("uri") or ""),
                "name": str(pl.get("name") or query),
            }
    return None


def _format_track_list(
    items: list[dict[str, Any]],
    header: str,
    unwrap_track: bool = True,
    numbered: bool = False,
) -> str:
    lines = []
    for idx, entry in enumerate(items[:10], 1):
        tr = (entry.get("track") or {}) if unwrap_track else entry
        artists = ", ".join(a.get("name", "") for a in (tr.get("artists") or []) if a.get("name")) or "Unknown"
        prefix = f"{idx}." if numbered else "-"
        lines.append(f"{prefix} {tr.get('name', 'Unknown')} — {artists}")
    return f"{header}\n" + "\n".join(lines)


def _extract_track_records(items: list[dict[str, Any]], unwrap_track: bool = True) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    seen_uris: set[str] = set()
    for entry in items:
        tr = (entry.get("track") or {}) if unwrap_track else entry
        if not isinstance(tr, dict):
            continue
        uri = str(tr.get("uri") or "")
        if not uri or uri in seen_uris:
            continue
        artists = [str(a.get("name") or "").strip() for a in (tr.get("artists") or []) if a.get("name")]
        if not artists:
            artists = ["Unknown Artist"]
        seen_uris.add(uri)
        records.append(
            {
                "uri": uri,
                "name": str(tr.get("name") or "Unknown Track"),
                "primary_artist": artists[0],
                "artists": artists,
            }
        )
    return records


def _fetch_user_tracks_pool(token: str, source_hint: str = "") -> tuple[list[dict[str, Any]], str]:
    """Fetch user's saved/top/playlist tracks cleanly for singer-based grouping."""
    src = (source_hint or "").strip()
    low = src.lower()

    if low.startswith("playlist:"):
        pl_name = src.split(":", 1)[1].strip()
        pl = _find_playlist(pl_name, token)
        if pl and pl.get("id"):
            st, data = _spotify_api_request("GET", f"/playlists/{pl['id']}/tracks?limit=50", token)
            if st == 200 and data:
                return _extract_track_records(data.get("items") or [], unwrap_track=True), f"playlist '{pl['name']}'"

    collected: list[dict[str, Any]] = []
    seen_uris: set[str] = set()
    for offset in (0, 50):
        st, data = _spotify_api_request("GET", f"/me/tracks?limit=50&offset={offset}", token)
        if st != 200 or not data:
            break
        batch = _extract_track_records(data.get("items") or [], unwrap_track=True)
        for rec in batch:
            if rec["uri"] not in seen_uris:
                seen_uris.add(rec["uri"])
                collected.append(rec)
        if len(data.get("items") or []) < 50:
            break

    if len(collected) < 10:
        st_top, top_data = _spotify_api_request("GET", "/me/top/tracks?limit=50&time_range=medium_term", token)
        if st_top == 200 and top_data:
            for rec in _extract_track_records(top_data.get("items") or [], unwrap_track=False):
                if rec["uri"] not in seen_uris:
                    seen_uris.add(rec["uri"])
                    collected.append(rec)

    return collected, "Liked Songs & Top Tracks"


def _group_tracks_by_artist(records: list[dict[str, Any]]) -> list[tuple[str, list[dict[str, Any]]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    display_names: dict[str, str] = {}
    for rec in records:
        artist = rec["primary_artist"]
        key = _norm_music_text(artist) or "unknown"
        display_names.setdefault(key, artist)
        groups.setdefault(key, []).append(rec)
    sorted_keys = sorted(groups.keys(), key=lambda k: (-len(groups[k]), display_names[k].lower()))
    return [(display_names[k], groups[k]) for k in sorted_keys]


def _get_or_create_playlist(playlist_name: str, token: str, description: str) -> dict[str, str] | None:
    existing = _find_playlist(playlist_name, token)
    if existing and existing.get("id") and _norm_music_text(existing["name"]) == _norm_music_text(playlist_name):
        return existing

    me_st, me_data = _spotify_api_request("GET", "/me", token)
    if me_st != 200 or not me_data or not me_data.get("id"):
        return None
    user_id = urllib.parse.quote(str(me_data["id"]))
    cr_st, cr_data = _spotify_api_request(
        "POST",
        f"/users/{user_id}/playlists",
        token,
        json_body={"name": playlist_name[:100], "public": False, "description": description[:250]},
    )
    if cr_st in (200, 201) and cr_data and cr_data.get("id"):
        return {
            "id": str(cr_data["id"]),
            "uri": str(cr_data.get("uri") or ""),
            "name": str(cr_data.get("name") or playlist_name),
        }
    return None


def _add_unique_tracks_to_playlist(playlist_id: str, uris: list[str], token: str) -> int:
    if not uris:
        return 0
    existing_uris: set[str] = set()
    st_ex, ex_data = _spotify_api_request("GET", f"/playlists/{playlist_id}/tracks?limit=100&fields=items(track(uri))", token)
    if st_ex == 200 and ex_data:
        for item in ex_data.get("items") or []:
            tr = item.get("track") or {}
            if tr.get("uri"):
                existing_uris.add(str(tr["uri"]))
    to_add = [u for u in uris if u not in existing_uris]
    added = 0
    for i in range(0, len(to_add), 50):
        chunk = to_add[i : i + 50]
        add_st, _ = _spotify_api_request("POST", f"/playlists/{playlist_id}/tracks", token, json_body={"uris": chunk})
        if add_st in (200, 201):
            added += len(chunk)
    return added


def _split_music_by_singer(query: str, token: str, auto_create: bool = False) -> str:
    raw = (query or "").strip()
    source_hint = ""
    artist_target = ""
    custom_playlist_name = ""

    if "->" in raw:
        left, right = raw.split("->", 1)
        raw = left.strip()
        custom_playlist_name = right.strip()
    if "|" in raw:
        left, right = raw.split("|", 1)
        source_hint = left.strip()
        artist_target = right.strip()
    elif raw.lower().startswith("playlist:"):
        source_hint = raw
    elif raw.lower() not in {"", "all", "auto", "top", "liked", "liked_songs", "singers", "artists"}:
        artist_target = raw

    records, src_label = _fetch_user_tracks_pool(token, source_hint=source_hint)
    if not records:
        return f"No saved Spotify tracks found in {src_label} to split by singer."

    grouped = _group_tracks_by_artist(records)

    # Preview / summary mode when no specific artist is requested and not auto-creating playlists
    if not artist_target and not auto_create and raw.lower() not in {"auto", "top"}:
        lines = [f"Singer breakdown across {len(records)} tracks ({src_label}):"]
        for artist_name, tracks in grouped[:10]:
            titles = ", ".join(t["name"] for t in tracks[:3])
            suffix = f" (+{len(tracks) - 3} more)" if len(tracks) > 3 else ""
            lines.append(f"- {artist_name} ({len(tracks)}): {titles}{suffix}")
        lines.append("Say a singer's name (or 'auto split top singers') to build Spotify playlists for them.")
        return "\n".join(lines)

    # Auto-create playlists for top 3 singers with >= 2 tracks (or top 2 overall)
    if not artist_target:
        chosen = [(a, ts) for a, ts in grouped if len(ts) >= 2][:3] or grouped[:2]
        summaries = []
        for artist_name, tracks in chosen:
            pl_name = f"{artist_name} Mix"
            pl = _get_or_create_playlist(pl_name, token, f"Auto-grouped {artist_name} tracks by Rufus.")
            if not pl:
                continue
            added = _add_unique_tracks_to_playlist(pl["id"], [t["uri"] for t in tracks], token)
            summaries.append(f"'{pl['name']}' (+{added}/{len(tracks)} songs)")
        if not summaries:
            return "Could not create singer playlists on Spotify right now (check OAuth playlist-modify permissions)."
        return "Split your library by singer on Spotify: " + ", ".join(summaries) + "."

    # Specific singer filter (in-context + fuzzy match across all artists on the track)
    norm_target = _norm_music_text(artist_target)
    matched = [
        rec
        for rec in records
        if any(
            norm_target in _norm_music_text(a)
            or SequenceMatcher(None, norm_target, _norm_music_text(a)).ratio() >= 0.82
            for a in rec["artists"]
        )
    ]
    if not matched:
        top_names = ", ".join(a for a, _ in grouped[:6])
        return f"No tracks by '{artist_target}' found in {src_label}. Top singers present: {top_names}."

    canonical_artist = matched[0]["primary_artist"]
    pl_name = custom_playlist_name or f"{canonical_artist} Mix"
    pl = _get_or_create_playlist(pl_name, token, f"Tracks by {canonical_artist}, grouped by Rufus.")
    if not pl:
        return f"Found {len(matched)} tracks by {canonical_artist}, but could not create playlist '{pl_name}' on Spotify."

    added = _add_unique_tracks_to_playlist(pl["id"], [t["uri"] for t in matched], token)
    return f"Added {added} '{canonical_artist}' track(s) ({len(matched)} matched) to Spotify playlist '{pl['name']}'."


def spotify_library(action: str, query: str = "") -> str:
    """Access or update Spotify playlists, Liked Songs, recently played tracks, top tracks, or artist splits."""
    act = (action or "").strip().lower()
    q = (query or "").strip()

    token, product = get_valid_access_token()
    if not token:
        return (
            "Spotify account is not connected yet. Connect your Spotify account in Apps & Skills -> Spotify first."
        )

    if act in {"split_by_artist", "create_artist_playlist"}:
        return _split_music_by_singer(q, token, auto_create=(act == "create_artist_playlist"))

    if act == "list_playlists":
        status, data = _spotify_api_request("GET", "/me/playlists?limit=15", token)
        if status != 200 or not data:
            return f"Could not fetch playlists (HTTP {status})."
        items = data.get("items") or []
        if not items:
            return "No playlists found on your Spotify account."
        lines = [f"- {pl.get('name', 'Untitled')} ({(pl.get('tracks') or {}).get('total', 0)} tracks)" for pl in items[:10]]
        return "Your Spotify playlists:\n" + "\n".join(lines)

    if act == "play_playlist":
        if not q:
            return "Specify a playlist name to play."
        playlist = _find_playlist(q, token)
        if not playlist or not playlist["uri"]:
            return f"Could not find a Spotify playlist matching '{q}'."
        if product == "premium":
            status, detail = _spotify_api_request("PUT", "/me/player/play", token, json_body={"context_uri": playlist["uri"]})
            if status in (200, 204):
                return f"Playing playlist '{playlist['name']}' on Spotify."
            if status == 403:
                downgrade_to_free()
            elif status == 404:
                try:
                    os.startfile("spotify:")
                    time.sleep(2.0)
                    st2, _ = _spotify_api_request("PUT", "/me/player/play", token, json_body={"context_uri": playlist["uri"]})
                    if st2 in (200, 204):
                        return f"Playing playlist '{playlist['name']}' on Spotify."
                except Exception:
                    pass
        try:
            os.startfile(playlist["uri"])
            return f"Opened playlist '{playlist['name']}' in Spotify."
        except Exception:
            return f"Found playlist '{playlist['name']}' ({playlist['uri']}), but could not launch Spotify locally."

    if act == "like_current":
        status, data = _spotify_api_request("GET", "/me/player/currently-playing", token)
        if status == 204 or not data or not data.get("item"):
            return "Nothing is currently playing on Spotify to save."
        if status != 200:
            return f"Could not read currently playing track (HTTP {status})."
        item = data["item"]
        track_id = str(item.get("id") or "")
        title = str(item.get("name") or "Unknown Track")
        if not track_id:
            return "Current item does not have a Spotify track ID."
        save_status, _ = _spotify_api_request("PUT", "/me/tracks", token, json_body={"ids": [track_id]})
        if save_status in (200, 204):
            return f"Saved '{title}' to your Liked Songs."
        return f"Could not save '{title}' to Liked Songs (HTTP {save_status})."

    if act == "add_current_to_playlist":
        if not q:
            return "Specify the target playlist name."
        status, data = _spotify_api_request("GET", "/me/player/currently-playing", token)
        if status == 204 or not data or not data.get("item"):
            return "Nothing is currently playing on Spotify to add."
        if status != 200:
            return f"Could not read currently playing track (HTTP {status})."
        item = data["item"]
        track_uri = str(item.get("uri") or "")
        title = str(item.get("name") or "Unknown Track")
        if not track_uri:
            return "Current item does not have a playable Spotify URI."
        playlist = _find_playlist(q, token)
        if not playlist or not playlist["id"]:
            return f"Could not find a Spotify playlist matching '{q}'."
        add_status, _ = _spotify_api_request(
            "POST",
            f"/playlists/{playlist['id']}/tracks",
            token,
            json_body={"uris": [track_uri]},
        )
        if add_status in (200, 201):
            return f"Added '{title}' to playlist '{playlist['name']}'."
        return f"Could not add '{title}' to '{playlist['name']}' (HTTP {add_status})."

    track_list_endpoints = {
        "liked_songs": ("/me/tracks?limit=10", "Your recent Liked Songs:", True, False, "You have no Liked Songs yet."),
        "recently_played": ("/me/player/recently-played?limit=10", "Recently played on Spotify:", True, False, "No recently played tracks found."),
        "top_tracks": ("/me/top/tracks?limit=10&time_range=short_term", "Your top Spotify tracks:", False, True, "No top tracks data available yet."),
    }
    if act in track_list_endpoints:
        endpoint, header, unwrap, numbered, empty_msg = track_list_endpoints[act]
        status, data = _spotify_api_request("GET", endpoint, token)
        if status != 200 or not data:
            return f"Could not fetch Spotify tracks (HTTP {status})."
        items = data.get("items") or []
        if not items:
            return empty_msg
        return _format_track_list(items, header, unwrap_track=unwrap, numbered=numbered)

    return f"Unsupported Spotify library action '{action}'."
