"""Looking at pictures, videos and documents from the chat again."""
import logging
import os
import time
import uuid
from typing import Optional

from core.history import image
from core.llm import Media
from core.tools import Connector, Context, ToolResult, UserId, tool

logger = logging.getLogger(__name__)

# Shared with tools in other containers, which get the path of a file
SHARED_DIR = os.getenv("SHARED_MEDIA_DIR", "/tmp/gemini_media")
MAX_VIEW_BYTES = int(4.5 * 1024 * 1024)
MAX_PDF_BYTES = 14 * 1024 * 1024
MAX_DISK_BYTES = 7 * 1024 * 1024
MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp",
        "mp4": "video/mp4", "webm": "video/webm", "pdf": "application/pdf"}


def _extension(name: str, default: str) -> str:
    extension = name.rpartition(".")[2].lower() if "." in name else ""
    return extension if extension.isalnum() else default


def _remove_old_files(max_age: int = 3600) -> None:
    for entry in os.scandir(SHARED_DIR):
        # The music server keeps its own files (music_*) here and removes them itself
        if entry.is_file() and not entry.name.startswith("music_") and time.time() - entry.stat().st_mtime > max_age:
            try:
                os.remove(entry.path)
            except OSError as e:
                logger.error(f"Could not delete {entry.path}: {e}")


class MediaTools(Connector):
    name = "media"

    @tool
    async def analyze_past_media(self, ctx: Context, file_id: str, specific_question: str = "") -> ToolResult:
        """Fetch and view the full, original image, video, or PDF document from the chat history. Use this if you need to look closer at a photo, video, or PDF sent previously that only has a text placeholder/summary in your history.
        Args:
            file_id: The exact FileID found in the history placeholder (e.g. FileID: AgAD...).
            specific_question: Optional. What specifically do you want to look for in this image/video/PDF?
        """
        file = await ctx.client.file(file_id)
        mime = MIME.get(_extension(file.name, "jpeg"), "image/jpeg")
        limit = MAX_PDF_BYTES if mime == "application/pdf" else MAX_VIEW_BYTES
        if len(file.data) > limit:
            return ToolResult({"error": f"File too large (over {limit / 1024 / 1024:.1f}MB limit). I cannot process it in full resolution."})
        return ToolResult({"result": f"Success. The raw media file {file_id} is loaded and presented for visual inspection."},
                          media=[Media(file.data, mime)])

    @tool
    async def download_media_to_disk(self, ctx: Context, file_id: str) -> dict:
        """CRITICAL: You MUST call this tool FIRST if you intend to use any external tool that requires a local `file_path` (like reverse_image_search). Chat media is kept in RAM. This tool saves it to disk and returns the absolute path so you can pass it to other tools.
        Args:
            file_id: The exact FileID of the media.
        """
        file = await ctx.client.file(file_id)
        if len(file.data) > MAX_DISK_BYTES:
            return {"error": "File too large (over 7MB limit for saving to disk)."}
        os.makedirs(SHARED_DIR, exist_ok=True)
        _remove_old_files()
        path = os.path.join(SHARED_DIR, f"{uuid.uuid4().hex}.{_extension(file.name, 'jpg')}")
        with open(path, "wb") as f:
            f.write(file.data)
        return {"result": "Success", "file_path": path,
                "instruction": "You can now use this absolute `file_path` with other tools that require a local file path."}

    @tool
    async def get_profile_photo(self, ctx: Context, user_id: Optional[UserId] = None) -> ToolResult:
        """Retrieve the profile photo of yourself (Mia) or another user in the chat so you can see them/yourself.
        Args:
            user_id: Optional. The ID of the user whose profile photo you want to retrieve. If not specified or None, retrieves your own (Mia's) profile photo.
        """
        who = f"user {user_id}" if user_id else "Mia"
        photo = await ctx.client.avatar(user_id or None)
        if not photo:
            return ToolResult({"error": f"There is no profile photo of {who}."})
        return ToolResult({"status": "success", "result": f"Profile photo of {who} loaded successfully."}, media=[image(photo)])
