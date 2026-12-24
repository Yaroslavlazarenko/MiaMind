import asyncio
import io
import logging
import os
import re
import shutil
import tempfile
import time
import uuid
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

import httpx
from google.genai.types import GenerateContentConfig
from PIL import Image

from core.config import Config
from core.key_manager import get_key_manager

logger = logging.getLogger(__name__)

TIKTOK_URL_RE = re.compile(
    r"https?://(?:(?:www|m|vm|vt)\.)?tiktok\.com/[^\s<>\"'\)\]\*]+",
    re.IGNORECASE,
)

MAX_INLINE_VIDEO_BYTES = int(4.2 * 1024 * 1024)
MAX_SLIDESHOW_TOTAL_BYTES = int(3.8 * 1024 * 1024)
MAX_RAW_DOWNLOAD_BYTES = 35 * 1024 * 1024
CACHE_TTL_SECONDS = 900
CACHE_MAX_ENTRIES = 50

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def extract_tiktok_urls(text: str) -> List[str]:
    """Extract unique TikTok URLs from text, stripping trailing punctuation."""
    if not text:
        return []
    seen = set()
    urls: List[str] = []
    for match in TIKTOK_URL_RE.findall(text):
        cleaned = match.rstrip(".,!?:;)\"'`>")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            urls.append(cleaned)
    return urls


def _compress_image_sync(raw_bytes: bytes, max_dim: int = 1280, quality: int = 82) -> Optional[bytes]:
    try:
        img = Image.open(io.BytesIO(raw_bytes))
        if img.mode in ("RGBA", "P", "LA"):
            img = img.convert("RGB")
        elif img.mode != "RGB":
            img = img.convert("RGB")
        img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=quality)
        return out.getvalue()
    except Exception as e:
        logger.warning(f"Failed to compress TikTok slide image: {e}")
        return None


def _ytdlp_download_sync(url: str, output_path: str) -> Optional[Dict[str, Any]]:
    """Fallback downloader using yt-dlp when tikwm.com is unavailable."""
    try:
        import yt_dlp
    except ImportError:
        logger.warning("yt-dlp not installed; cannot run TikTok fallback.")
        return None

    opts = {
        "quiet": True,
        "no_warnings": True,
        "outtmpl": output_path,
        "format": "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]/b",
        "merge_output_format": "mp4",
        "max_filesize": MAX_RAW_DOWNLOAD_BYTES,
        "socket_timeout": 15,
        "http_headers": {"User-Agent": BROWSER_UA},
    }
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
        if not info:
            return None
        actual_path = output_path
        if not os.path.exists(actual_path):
            # yt-dlp may append extension if merged
            for ext in (".mp4", ".webm", ".mkv"):
                if os.path.exists(output_path + ext):
                    actual_path = output_path + ext
                    break
        if not os.path.exists(actual_path) or os.path.getsize(actual_path) == 0:
            return None
        return {
            "path": actual_path,
            "title": (info.get("title") or info.get("description") or "").strip(),
            "author": (info.get("uploader") or info.get("creator") or "TikTok User").strip(),
            "author_handle": (info.get("uploader_id") or info.get("channel_id") or "").strip(),
            "duration": int(info.get("duration") or 0),
            "music": (info.get("track") or "").strip(),
        }
    except Exception as e:
        logger.warning(f"yt-dlp TikTok fallback failed for {url}: {e}")
        return None


class TikTokService:
    def __init__(self, config: Optional[Config] = None):
        self.config = config or Config()
        self.summary_model = "gemini-fast"
        self._cache: Dict[str, Dict[str, Any]] = {}

    def _get_cached(self, url: str) -> Optional[Dict[str, Any]]:
        now = time.monotonic()
        expired = [k for k, v in self._cache.items() if now - v["ts"] > CACHE_TTL_SECONDS]
        for k in expired:
            del self._cache[k]
        entry = self._cache.get(url)
        if entry:
            return entry["data"]
        return None

    def _set_cache(self, url: str, data: Dict[str, Any]) -> None:
        if len(self._cache) >= CACHE_MAX_ENTRIES:
            oldest_key = min(self._cache, key=lambda k: self._cache[k]["ts"])
            del self._cache[oldest_key]
        self._cache[url] = {"ts": time.monotonic(), "data": data}

    async def _fetch_tikwm(self, client: httpx.AsyncClient, url: str) -> Optional[Dict[str, Any]]:
        api_url = "https://www.tikwm.com/api/"
        for attempt in range(2):
            try:
                resp = await client.get(
                    api_url,
                    params={"url": url},
                    headers={"User-Agent": BROWSER_UA},
                    timeout=15.0,
                )
                if resp.status_code == 429 and attempt == 0:
                    await asyncio.sleep(1.3)
                    continue
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("code") == 0 and isinstance(payload.get("data"), dict):
                    return payload["data"]
                msg = str(payload.get("msg") or "")
                if ("limit" in msg.lower() or payload.get("code") == -1) and attempt == 0:
                    await asyncio.sleep(1.3)
                    continue
                logger.warning(f"TikWM returned non-zero code for {url}: {msg}")
                return None
            except Exception as e:
                logger.warning(f"TikWM request failed (attempt {attempt + 1}) for {url}: {e}")
                if attempt == 0:
                    await asyncio.sleep(1.0)
        return None

    async def _run_ffmpeg(self, args: List[str], timeout: float = 45.0) -> bool:
        ffmpeg_bin = shutil.which("ffmpeg") or "/usr/local/bin/ffmpeg"
        if not os.path.exists(ffmpeg_bin) and not shutil.which("ffmpeg"):
            logger.error("ffmpeg binary not found; cannot compress TikTok video.")
            return False
        try:
            proc = await asyncio.create_subprocess_exec(
                ffmpeg_bin,
                *args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            if proc.returncode != 0:
                err_tail = stderr.decode(errors="replace")[-300:] if stderr else ""
                logger.warning(f"ffmpeg exited with {proc.returncode}: {err_tail}")
                return False
            return True
        except asyncio.TimeoutError:
            logger.warning("ffmpeg timed out while processing TikTok video.")
            return False
        except Exception as e:
            logger.warning(f"ffmpeg execution error: {e}")
            return False

    async def _process_video_file(
        self,
        raw_path: str,
        transcription_service=None,
    ) -> Dict[str, Any]:
        """Compress downloaded TikTok video to fit Gemini inline limit, or extract audio fallback."""
        temp_id = uuid.uuid4().hex[:8]
        comp1_path = f"/tmp/tk_{temp_id}_c1.mp4"
        comp2_path = f"/tmp/tk_{temp_id}_c2.mp4"
        audio_path = f"/tmp/tk_{temp_id}_aud.ogg"

        try:
            # Pass 1: 360p fast x264
            ok = await self._run_ffmpeg([
                "-y", "-i", raw_path,
                "-vf", "scale=-2:360",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "32",
                "-c:a", "aac", "-b:a", "48k",
                "-movflags", "+faststart",
                comp1_path,
            ], timeout=45.0)

            candidate_path = comp1_path if (ok and os.path.exists(comp1_path) and os.path.getsize(comp1_path) > 0) else raw_path

            if os.path.getsize(candidate_path) <= MAX_INLINE_VIDEO_BYTES:
                with open(candidate_path, "rb") as f:
                    return {"media_items": [{"mime_type": "video/mp4", "data": f.read()}], "transcript": ""}

            # Pass 2: tighter 240p 15fps with size cap
            ok2 = await self._run_ffmpeg([
                "-y", "-i", raw_path,
                "-vf", "scale=-2:240", "-r", "15",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "36",
                "-c:a", "aac", "-b:a", "32k",
                "-fs", str(MAX_INLINE_VIDEO_BYTES - 100_000),
                "-movflags", "+faststart",
                comp2_path,
            ], timeout=45.0)

            if ok2 and os.path.exists(comp2_path) and 0 < os.path.getsize(comp2_path) <= MAX_INLINE_VIDEO_BYTES:
                with open(comp2_path, "rb") as f:
                    return {"media_items": [{"mime_type": "video/mp4", "data": f.read()}], "transcript": ""}

            # Fallback: extract audio only if video is very long (> 4.2 MB even at 240p)
            ok_aud = await self._run_ffmpeg([
                "-y", "-i", raw_path,
                "-vn", "-acodec", "libopus", "-b:a", "48k",
                "-fs", str(MAX_INLINE_VIDEO_BYTES - 100_000),
                audio_path,
            ], timeout=45.0)

            if ok_aud and os.path.exists(audio_path) and os.path.getsize(audio_path) > 0:
                with open(audio_path, "rb") as f:
                    aud_bytes = f.read()
                transcript = ""
                if transcription_service and getattr(transcription_service, "is_configured", False):
                    try:
                        transcript = await transcription_service.transcribe_audio(aud_bytes) or ""
                    except Exception as te:
                        logger.warning(f"TikTok audio transcription failed: {te}")
                return {
                    "media_items": [{"mime_type": "audio/ogg", "data": aud_bytes}],
                    "transcript": transcript,
                }

            return {"media_items": [], "transcript": ""}
        finally:
            for p in (comp1_path, comp2_path, audio_path):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass

    async def _summarize_media(
        self,
        media_items: List[Dict[str, Any]],
        title: str,
        is_slideshow: bool,
        transcript: str = "",
    ) -> str:
        """Generate a concise Russian description for chat history & text-only fallback."""
        if not media_items and not transcript:
            return f"Название: {title}." if title else ""

        parts: List[Any] = []
        if is_slideshow:
            prompt_text = (
                f"Это слайдшоу/карусель фотографий из TikTok с описанием: '{title}'. "
                "Кратко (в 2-4 предложениях) опиши содержание слайдов, текст на них и общий сюжет/мем на русском языке."
            )
        elif media_items and media_items[0]["mime_type"].startswith("audio/"):
            extra = f"\nТранскрипция речи: {transcript}" if transcript else ""
            prompt_text = (
                f"Это аудиодорожка длинного видео из TikTok с названием: '{title}'.{extra}\n"
                "Кратко (в 2-3 предложениях) перескажи на русском языке, о чём идёт речь в ролике."
            )
        else:
            prompt_text = (
                f"Это видео из TikTok с названием: '{title}'. "
                "Лаконично (в 2-3 предложениях) опиши на русском языке, что происходит в видео, кто в кадре, "
                "что говорят или написано на экране, и в чём суть/юмор ролика."
            )

        parts.append({"text": prompt_text})
        for item in media_items:
            parts.append({"inline_data": {"mime_type": item["mime_type"], "data": item["data"]}})

        key_manager = get_key_manager()
        for model in (self.summary_model, self.config.gemini_api_model):
            try:
                resp = await key_manager.generate_content_async(
                    model=model,
                    contents=[{"role": "user", "parts": parts}],
                    config=GenerateContentConfig(temperature=0.3),
                )
                if resp and resp.text:
                    return resp.text.strip()
            except Exception as e:
                logger.warning(f"TikTok summary generation failed with model {model}: {e}")

        if transcript:
            return f"Аудио из видео: {transcript}"
        return f"Название видео: {title}." if title else "Видео загружено."

    async def analyze_url(
        self,
        url: str,
        generate_summary: bool = True,
        transcription_service=None,
    ) -> Optional[Dict[str, Any]]:
        clean_url = url.strip()
        cached = self._get_cached(clean_url)
        if cached:
            if generate_summary and not cached.get("description") and cached.get("media_items"):
                cached["description"] = await self._summarize_media(
                    cached["media_items"],
                    cached.get("title", ""),
                    cached.get("is_slideshow", False),
                    cached.get("transcript", ""),
                )
            return cached

        title = ""
        author = "TikTok User"
        author_handle = ""
        duration = 0
        music = ""
        is_slideshow = False
        media_items: List[Dict[str, Any]] = []
        transcript = ""

        async with httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": BROWSER_UA}) as client:
            d = await self._fetch_tikwm(client, clean_url)

            if d:
                title = (d.get("title") or "").strip()
                author_obj = d.get("author") if isinstance(d.get("author"), dict) else {}
                author = (author_obj.get("nickname") or author_obj.get("unique_id") or "TikTok User").strip()
                author_handle = (author_obj.get("unique_id") or "").strip()
                duration = int(d.get("duration") or 0)
                music_obj = d.get("music_info") if isinstance(d.get("music_info"), dict) else {}
                if music_obj.get("title"):
                    m_title = music_obj.get("title", "").strip()
                    m_author = music_obj.get("author", "").strip()
                    music = f"{m_title} — {m_author}" if m_author else m_title

                images = d.get("images") or []
                if isinstance(images, list) and len(images) > 0:
                    is_slideshow = True
                    slide_urls = [urljoin("https://www.tikwm.com", u) for u in images[:10] if u]
                    logger.info(f"Processing TikTok photo slideshow with {len(slide_urls)} slides: {clean_url}")

                    async def _fetch_slide(s_url: str) -> Optional[bytes]:
                        try:
                            r = await client.get(s_url, timeout=10.0)
                            r.raise_for_status()
                            return r.content
                        except Exception as err:
                            logger.warning(f"Failed to fetch TikTok slide {s_url}: {err}")
                            return None

                    raw_slides = await asyncio.gather(*[_fetch_slide(u) for u in slide_urls])
                    quality = 82 if len(slide_urls) <= 6 else 70
                    total_bytes = 0
                    for raw_b in raw_slides:
                        if not raw_b:
                            continue
                        comp_b = await asyncio.to_thread(_compress_image_sync, raw_b, 1280, quality)
                        if comp_b and total_bytes + len(comp_b) <= MAX_SLIDESHOW_TOTAL_BYTES:
                            media_items.append({"mime_type": "image/jpeg", "data": comp_b})
                            total_bytes += len(comp_b)
                else:
                    raw_play = d.get("play") or d.get("wmplay")
                    if raw_play:
                        play_url = urljoin("https://www.tikwm.com", raw_play)
                        raw_path = f"/tmp/tk_{uuid.uuid4().hex[:8]}_raw.mp4"
                        try:
                            logger.info(f"Downloading TikTok video via tikwm: {title[:50]}...")
                            downloaded = 0
                            async with client.stream("GET", play_url, timeout=25.0) as vr:
                                vr.raise_for_status()
                                with open(raw_path, "wb") as f_out:
                                    async for chunk in vr.aiter_bytes(chunk_size=65536):
                                        downloaded += len(chunk)
                                        if downloaded > MAX_RAW_DOWNLOAD_BYTES:
                                            raise ValueError(f"TikTok video exceeds {MAX_RAW_DOWNLOAD_BYTES} byte cap")
                                        f_out.write(chunk)
                            proc_res = await self._process_video_file(raw_path, transcription_service=transcription_service)
                            media_items = proc_res["media_items"]
                            transcript = proc_res["transcript"]
                        except Exception as vid_err:
                            logger.warning(f"Error downloading/processing tikwm video: {vid_err}")
                        finally:
                            if os.path.exists(raw_path):
                                try:
                                    os.remove(raw_path)
                                except OSError:
                                    pass

        # Fallback to yt-dlp if tikwm failed or produced no media (and wasn't an empty slideshow)
        if not media_items:
            tmp_base = f"/tmp/tk_{uuid.uuid4().hex[:8]}_ytdlp.mp4"
            yt_res = await asyncio.to_thread(_ytdlp_download_sync, clean_url, tmp_base)
            if yt_res:
                actual_path = yt_res["path"]
                try:
                    title = title or yt_res["title"]
                    if author == "TikTok User" and yt_res["author"]:
                        author = yt_res["author"]
                    author_handle = author_handle or yt_res["author_handle"]
                    duration = duration or yt_res["duration"]
                    music = music or yt_res["music"]
                    proc_res = await self._process_video_file(actual_path, transcription_service=transcription_service)
                    media_items = proc_res["media_items"]
                    transcript = proc_res["transcript"]
                finally:
                    for p in (tmp_base, actual_path):
                        if p and os.path.exists(p):
                            try:
                                os.remove(p)
                            except OSError:
                                pass

        if not media_items and not title and not transcript:
            logger.warning(f"Failed to extract TikTok media or metadata for {clean_url}")
            return None

        description = ""
        if generate_summary:
            description = await self._summarize_media(media_items, title, is_slideshow, transcript)
        elif transcript:
            description = f"Транскрипция речи: {transcript}"

        result = {
            "url": clean_url,
            "author": author,
            "author_handle": author_handle,
            "title": title,
            "duration": duration,
            "music": music,
            "is_slideshow": is_slideshow,
            "media_items": media_items,
            "transcript": transcript,
            "description": description,
        }
        self._set_cache(clean_url, result)
        return result

    async def extract_and_analyze(self, url: str) -> Optional[Dict[str, Any]]:
        """Backwards-compatible alias."""
        return await self.analyze_url(url, generate_summary=True)


_tiktok_service: Optional[TikTokService] = None


def get_tiktok_service() -> TikTokService:
    global _tiktok_service
    if _tiktok_service is None:
        _tiktok_service = TikTokService()
    return _tiktok_service
