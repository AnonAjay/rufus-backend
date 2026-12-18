"""
Standalone Spotify MCP Server for Rufus.
Can be executed via stdio by McpClientManager or any MCP-compliant client.
"""
from typing import Annotated, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from app.mcp_servers.spotify.tools import (
    spotify_control as _spotify_control,
    spotify_get_current_track as _spotify_get_current_track,
    spotify_library as _spotify_library,
)

mcp = FastMCP("spotify-mcp")


@mcp.tool()
def spotify_control(
    command: Annotated[
        Literal["play", "pause", "resume", "stop", "next", "previous", "search", "volume"],
        Field(description="Playback command: play, pause, resume, next, previous, search, or volume"),
    ],
    query: Annotated[
        str,
        Field(description="Song name, artist, album, or volume percentage (0-100)"),
    ] = "",
) -> str:
    """Controls music playback or searches for tracks/artists on Spotify."""
    return _spotify_control(command=command, query=query)


@mcp.tool()
def spotify_get_current_track() -> str:
    """Checks what song and artist are currently playing on Spotify."""
    return _spotify_get_current_track()


@mcp.tool()
def spotify_library(
    action: Annotated[
        Literal[
            "list_playlists",
            "play_playlist",
            "like_current",
            "add_current_to_playlist",
            "liked_songs",
            "recently_played",
            "top_tracks",
            "split_by_artist",
            "create_artist_playlist",
        ],
        Field(description="Library or playlist action to perform on the connected Spotify account."),
    ],
    query: Annotated[
        str,
        Field(
            description=(
                "Playlist name for play_playlist/add_current_to_playlist, OR singer/artist name "
                "(e.g. 'Arijit Singh' or 'Arijit Singh -> Chill Arijit' or 'auto') for split_by_artist/create_artist_playlist."
            )
        ),
    ] = "",
) -> str:
    """Lists/plays Spotify playlists, likes the current song, groups/splits saved music by singer into playlists, or reads liked/recent/top tracks."""
    return _spotify_library(action=action, query=query)


if __name__ == "__main__":
    mcp.run()
