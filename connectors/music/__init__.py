"""Finding songs and sending them to the chat."""
from typing import Optional

from connectors.music.youtube import MusicService
from core.tools import Audio, Connector, Context, ToolResult, tool


class Music(Connector):
    name = "music"
    requires = "audio"

    def __init__(self):
        super().__init__()
        self._service = MusicService()

    @tool
    async def search_music(self, ctx: Context, query: str, limit: int = 5) -> dict:
        """Search for music tracks across major platforms (SoundCloud, MP3 databases) to inspect available tracks, artists, versions (original vs remix), and durations before sending.
        Call this FIRST when asked for a song so you can see exact matching versions and their track IDs.
        Args:
            query: The song title and/or artist name to search for (e.g. 'Rammstein Du Hast', 'Nirvana Smells Like Teen Spirit').
            limit: Maximum results to return (default 5).
        """
        tracks = await self._service.search_music(query, limit=max(1, min(limit, 20)))
        if not tracks:
            return {"status": "not_found", "query": query, "message": f"No tracks found for '{query}'."}
        return {"status": "success", "query": query, "tracks": tracks,
                "instruction": "Tracks found! Pick the best track_id and call send_music(track_id=..., caption=...) to send it to the chat, or explain your pick."}

    @tool
    async def send_music(self, ctx: Context, track_id: Optional[str] = None, query: Optional[str] = None,
                         caption: Optional[str] = None) -> ToolResult:
        """Send a music track to the chat as a playable audio file (mp3) with player, title, and artist.
        Args:
            track_id: The exact track ID obtained from search_music (e.g. 'sc_422025744' or 'bob_27897'). Strongly recommended!
            query: Fallback query if calling without prior search (e.g. 'Rammstein Du Hast').
            caption: Optional short comment or caption from Mia to accompany the track.
        """
        path, title, performer = await self._service.download_track(track_id=track_id, query=query)
        if not path:
            return ToolResult({"status": "error", "message": f"Could not download audio track for '{track_id or query}'. It might be DRM-protected or unavailable."})
        return ToolResult({
            "status": "success", "title": title, "performer": performer,
            "instruction": "The audio track has been downloaded and scheduled for delivery into the chat.",
        }, outbox=[Audio(title=title, performer=performer, path=path, caption=caption or "")])
