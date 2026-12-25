"""Watching TikTok videos and slideshows."""
from connectors.tiktok.service import TikTokService, extract_tiktok_urls
from core.client import Batch
from core.llm import Media
from core.tools import Connector, Context, ToolResult, tool

MAX_LINKS = 2
MAX_MEDIA_BYTES = int(4.5 * 1024 * 1024)

RULE = "TIKTOK LINKS: If a TikTok link (tiktok.com, vm.tiktok.com, vt.tiktok.com) is discussed or referenced from chat history and you don't already see its video/images or `🎬 [Содержание видео/карусели]` in the current turn, ALWAYS call `watch_tiktok(url)` to watch it directly! NEVER use `check_url`, `fetch_web_page`, `web_fetch_exa`, or `ask_grok` on TikTok links."


def _media(video: dict) -> list:
    return [Media(m["data"], m["mime_type"]) for m in video.get("media_items") or []]


def _describe(video: dict) -> str:
    author = video.get("author") or "TikTok User"
    if video.get("author_handle"):
        author += f" (@{video['author_handle']})"
    length = f"{video['duration']}с | " if video.get("duration") else ""
    title = f"Описание: \"{video['title']}\"" if video.get("title") else "Без описания"
    music = f" | Музыка: {video['music']}" if video.get("music") else ""
    text = f"🎬 [TikTok от {author} | {length}{title}{music}]"
    return text + (f"\n🎬 [Содержание видео/карусели]: {video['description']}" if video.get("description") else "")


class TikTok(Connector):
    name = "tiktok"

    def __init__(self, llm, transcription):
        super().__init__()
        self._service = TikTokService(llm, transcription)

    async def prompt(self, ctx: Context) -> str:
        return "" if ctx.aloud else RULE

    async def enrich(self, ctx: Context, batch: Batch) -> None:
        """Watch the videos behind links in new messages, so that Mia has seen them before she answers."""
        links = extract_tiktok_urls("\n".join([batch.text] + [i.reply_text for i in batch.items if i.reply_text]))
        size = sum(len(m.data) for m in batch.media)
        for link in links[:MAX_LINKS]:
            video = await self._service.analyze_url(link, generate_summary=True)
            if not video:
                batch.text += (
                    f"\n\n[СИСТЕМА: Не удалось загрузить TikTok по ссылке {link} "
                    "(видео может быть удалено, приватным или недоступным). "
                    "НЕ пытайся открывать его через check_url/fetch_web_page/ask_grok — просто естественно скажи, что ролик не открывается.]")
                continue
            for media in _media(video):
                if size + len(media.data) <= MAX_MEDIA_BYTES:
                    batch.media.append(media)
                    size += len(media.data)
            about = _describe(video)
            batch.text = f"{batch.text}\n\n{about}".strip()
            # The history keeps the description, later answers do not see the video itself
            item = next((i for i in batch.items if link in (i.text or "")), batch.items[-1])
            item.db_text = f"{item.db_text or ''}\n\n{about}".strip()

    @tool
    async def watch_tiktok(self, ctx: Context, url: str) -> ToolResult:
        """Download and visually watch/analyze a TikTok video or photo slideshow (tiktok.com, vm.tiktok.com, vt.tiktok.com).
        Call this whenever a user refers to a TikTok link from chat history (or sends one that wasn't auto-analyzed yet) so you can actually see the video frames, read on-screen text, and hear the audio.
        NEVER use check_url, fetch_web_page, web_fetch_exa, or ask_grok for TikTok links — they only see blocked HTML metadata, whereas watch_tiktok downloads and shows you the actual video/slides.
        Args:
            url: The TikTok URL (e.g. 'https://vm.tiktok.com/ZN8Q5gbXN/' or 'https://www.tiktok.com/@user/video/123...').
        """
        video = await self._service.analyze_url(url.strip(), generate_summary=False)
        if not video or not (video.get("media_items") or video.get("description") or video.get("transcript")):
            return ToolResult({"status": "error", "message": (
                "Could not download this TikTok (it may be deleted, private, or unavailable). "
                "Do NOT call check_url, fetch_web_page, or ask_grok — just say naturally that the video won't open.")})
        media = _media(video)
        response = {
            "status": "success", "author": video.get("author") or "TikTok User", "author_handle": video.get("author_handle") or "",
            "title": video.get("title") or "", "duration_sec": video.get("duration") or 0,
            "music": video.get("music") or "", "is_slideshow": bool(video.get("is_slideshow")),
        }
        response.update({k: video[k] for k in ("description", "transcript") if video.get(k)})
        if media:
            response["note"] = "The TikTok video/images are attached visually below. Watch/read them carefully and react naturally as Mia."
        return ToolResult(response, media=media)
