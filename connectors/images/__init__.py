"""Drawing pictures, also from photos and avatars of the chat."""
import logging
import re
from typing import Any, List, Optional

from connectors.images.service import ImageGenerationService
from core.history import image, photo_id
from core.tools import Connector, Context, Image, ToolResult, tool

logger = logging.getLogger(__name__)

WITH_CAPTION = (
    "The actual generated image is attached right below for your visual check. "
    "It will be sent WITH the caption you already provided. "
    "If it looks good, leave your final text reply EMPTY (do NOT write a second caption or repeat the description). "
    "Only write a brief reply if you spot a clear defect worth flagging or if the user asked a separate question."
)
WITHOUT_CAPTION = (
    "The actual generated image is attached right below for your visual check. "
    "Inspect what was ACTUALLY drawn (positions, faces, details) before writing your caption! "
    "You may write one short accurate caption (it will be attached to the photo). "
    "If the user also asked for an explanation, story, calculation, or further assistance, proceed naturally."
)
NOTE_WITH_CAPTION = (
    "[Above is the actual generated image preview. Your caption is already attached. "
    "Do NOT add a second caption unless there is a clear visual mistake to flag or a separate question to answer.]"
)
NOTE_WITHOUT_CAPTION = "[Above is the actual generated image preview. Inspect it carefully and write one short accurate caption based on what is actually drawn.]"


class Images(Connector):
    name = "images"
    requires = "image"

    def __init__(self, config):
        super().__init__()
        self._service = ImageGenerationService(config)

    @tool
    async def generate_image(self, ctx: Context, prompt: str, aspect_ratio: str = "auto", image_size: str = "auto",
                             use_group_avatar: bool = False, reference_message_ids: Optional[List[int]] = None,
                             reference_avatar_users: Optional[List[str]] = None, caption: Optional[str] = None) -> ToolResult:
        """Generate high-quality AI artwork, photo, or illustration.
        Use this when the user asks to draw, generate, or create an image, photo, art, or avatar.
        Args:
            prompt: Detailed description of the image to generate (scene, objects, style, mood, lighting). For modifications, describe what to change and what to preserve from the reference.
            aspect_ratio: Exact image aspect ratio: '1:1' (square, avatar), '9:16' (vertical phone wallpaper, stories), '16:9' (wide landscape, desktop wallpaper), '4:3', '3:4', '3:2', '2:3', '4:5', '5:4', '21:9' (ultrawide banner), '1:4', '4:1', '1:8', '8:1', or 'auto' (model default, usually 1:1). Always specify explicitly when a non-square format fits the request.
            image_size: Output resolution tier: '512' (small fast preview), '1K' (standard ~1024px), '2K' (high-res ~2048px), '4K' (ultra-high-res ~4096px), or 'auto' (default). Use '2K' or '4K' when high resolution, crisp detail, or wallpaper quality is requested.
            use_group_avatar: Set to TRUE if the user asks to use, edit, improve, or restyle the GROUP/CHAT AVATAR (e.g. 'возьми аву группы', 'сделай нашу аву группы круче', 'сделай день на аве группы'). You have full access to the group's photo!
            reference_message_ids: Optional list of past message IDs containing photos in the chat to use as visual reference (e.g. [79230]). The system downloads and feeds the exact image files to the model.
            reference_avatar_users: Optional list of usernames, names, or IDs whose profile avatars should be used as reference (e.g. ['me', '@aleii', 'Мишаня']). You can pass MULTIPLE users to generate them together in one photo!
            caption: Optional short comment or caption from Mia to accompany the generated image.
        """
        references = []
        if use_group_avatar:
            references.append(await self._load(ctx.client.avatar(ctx.chat.id)))
        for message_id in reference_message_ids or []:
            message = await ctx.db.messages.find_one({"chat_id": ctx.chat.id, "message_id": message_id})
            photo = photo_id(message) if message else None
            if photo:
                references.append(await self._load(ctx.client.photo(photo)))
        avatars, loaded, missing = await self._avatars(ctx, reference_avatar_users or [])
        references = [r for r in references + avatars if r]

        try:
            data = await self._service.generate_image(prompt=prompt, reference_bytes=references or None,
                                                      aspect_ratio=aspect_ratio, image_size=image_size)
        except Exception as e:
            logger.error(f"Could not draw: {e}")
            return ToolResult({"error": f"Failed to generate image: {e}",
                               "instruction": "Respond playfully to the user explaining that you could not draw the image right now."})

        caption = (caption or "").strip()
        response: dict = {
            "result": "Image generated successfully and attached visually below for inspection before delivery.",
            "caption_already_set": bool(caption),
            "instruction": WITH_CAPTION if caption else WITHOUT_CAPTION,
        }
        if caption:
            response["caption"] = caption
        if loaded:
            response["avatars_loaded"] = loaded
        if missing:
            response["avatars_missing"] = missing
        return ToolResult(response, media=[image(data)], media_note=NOTE_WITH_CAPTION if caption else NOTE_WITHOUT_CAPTION,
                          outbox=[Image(data, prompt, caption)])

    @staticmethod
    async def _load(request: Any) -> Optional[bytes]:
        try:
            return await request
        except Exception as e:
            logger.warning(f"Could not load a reference picture: {e}")
            return None

    async def _avatars(self, ctx: Context, names: list) -> tuple:
        """Avatars of people given by id, @username or name: (pictures, loaded, missing)."""
        pictures, loaded, missing, seen = [], [], [], set()
        for name in (str(n).strip() for n in names):
            if not name:
                continue
            person = await self._find_person(ctx, name)
            if person is None:
                missing.append(f"{name} (not found)")
            elif person not in seen:
                seen.add(person)
                picture = await self._load(ctx.client.avatar(person))
                (loaded if picture else missing).append(f"{name} ({person})" if picture else f"{name} (no profile photo)")
                pictures.append(picture)
        return pictures, loaded, missing

    @staticmethod
    async def _find_person(ctx: Context, name: str) -> Any:
        if name.lower() in ("me", "my", "я", "мое", "мой"):
            return ctx.sender.id if ctx.sender else None
        if name.isdigit():
            return int(name)
        name = name.lstrip("@").strip()
        exact, part = {"$regex": f"^{re.escape(name)}$", "$options": "i"}, {"$regex": re.escape(name), "$options": "i"}
        user = await ctx.db.users.find_one({"$or": [{f: exact} for f in ("username", "first_name", "last_name")]})
        if not user and len(name) >= 3:
            user = await ctx.db.users.find_one({"$or": [{f: part} for f in ("first_name", "last_name")]})
        return user.get("telegram_id") if user else None
