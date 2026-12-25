import asyncio
import base64
import json
import logging
import os
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import Optional

import httpx
from fastmcp import FastMCP
from mcp.types import Icon
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("music-mcp")

MEDIA_DIR = Path(os.getenv("MUSIC_MEDIA_DIR", "/tmp/gemini_media"))
MEDIA_DIR.mkdir(parents=True, exist_ok=True)

# An address with the OpenAI chat API that offers the model `gemini-music`. There is no default: keys go there
GEMINI_WEB_CHAT_URL = os.getenv("GEMINI_WEB_CHAT_URL", "")
GEMINI_WEB_API_KEY = os.getenv("GEMINI_WEB_API_KEY", "")
GEMINI_GATEWAY_BASE = (os.getenv("GEMINI_BASE_URL") or "https://generativelanguage.googleapis.com").rstrip("/")
GEMINI_GATEWAY_KEY = os.getenv("GEMINI_API_KEY", "")
PUBLIC_BASE_URL = os.getenv("MUSIC_MCP_PUBLIC_URL", "http://127.0.0.1:8012").rstrip("/")
PORT = int(os.getenv("MUSIC_MCP_PORT", "8012"))

# MCP 2025-11-25 / SEP-973 icons (theme-neutral rounded-square SVG badges)
_ICONS = {
    "server": [Icon(src="data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA0OCA0OCIgd2lkdGg9IjQ4IiBoZWlnaHQ9IjQ4Ij48ZGVmcz48bGluZWFyR3JhZGllbnQgaWQ9Im1zIiB4MT0iMCIgeTE9IjAiIHgyPSIxIiB5Mj0iMSI+PHN0b3Agb2Zmc2V0PSIwJSIgc3RvcC1jb2xvcj0iI2VjNDg5OSIvPjxzdG9wIG9mZnNldD0iMTAwJSIgc3RvcC1jb2xvcj0iIzhiNWNmNiIvPjwvbGluZWFyR3JhZGllbnQ+PC9kZWZzPjxyZWN0IHdpZHRoPSI0OCIgaGVpZ2h0PSI0OCIgcng9IjEyIiBmaWxsPSJ1cmwoI21zKSIvPjxwYXRoIGQ9Ik0yMCAzMVYxNmwxNS0zdjE1IiBmaWxsPSJub25lIiBzdHJva2U9IiNmZmYiIHN0cm9rZS13aWR0aD0iMyIgc3Ryb2tlLWxpbmVjYXA9InJvdW5kIiBzdHJva2UtbGluZWpvaW49InJvdW5kIi8+PGNpcmNsZSBjeD0iMTYuNSIgY3k9IjMxLjUiIHI9IjQiIGZpbGw9IiNmZmYiLz48Y2lyY2xlIGN4PSIzMS41IiBjeT0iMjguNSIgcj0iNCIgZmlsbD0iI2ZmZiIvPjwvc3ZnPg==", mime_type="image/svg+xml", sizes=["any"])],
    "generate_music": [Icon(src="data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjAgMCA0OCA0OCIgd2lkdGg9IjQ4IiBoZWlnaHQ9IjQ4Ij48ZGVmcz48bGluZWFyR3JhZGllbnQgaWQ9Im1nIiB4MT0iMCIgeTE9IjAiIHgyPSIxIiB5Mj0iMSI+PHN0b3Agb2Zmc2V0PSIwJSIgc3RvcC1jb2xvcj0iI2Y0M2Y1ZSIvPjxzdG9wIG9mZnNldD0iMTAwJSIgc3RvcC1jb2xvcj0iI2VjNDg5OSIvPjwvbGluZWFyR3JhZGllbnQ+PC9kZWZzPjxyZWN0IHdpZHRoPSI0OCIgaGVpZ2h0PSI0OCIgcng9IjEyIiBmaWxsPSJ1cmwoI21nKSIvPjxwYXRoIGQ9Ik0yMSAzMVYxNWwxMi0yLjVWMjgiIGZpbGw9Im5vbmUiIHN0cm9rZT0iI2ZmZiIgc3Ryb2tlLXdpZHRoPSIyLjgiIHN0cm9rZS1saW5lY2FwPSJyb3VuZCIgc3Ryb2tlLWxpbmVqb2luPSJyb3VuZCIvPjxjaXJjbGUgY3g9IjE3LjUiIGN5PSIzMS41IiByPSIzLjgiIGZpbGw9IiNmZmYiLz48Y2lyY2xlIGN4PSIyOS41IiBjeT0iMjguNSIgcj0iMy44IiBmaWxsPSIjZmZmIi8+PHBhdGggZD0iTTEzIDEzYy40IDIgMS44IDMuNCAzLjggMy44LTIgLjQtMy40IDEuOC0zLjggMy44LS40LTItMS44LTMuNC0zLjgtMy44IDItLjQgMy40LTEuOCAzLjgtMy44eiIgZmlsbD0iI2ZmZiIvPjwvc3ZnPg==", mime_type="image/svg+xml", sizes=["any"])],
}

mcp = FastMCP("GeminiMusicMCP", icons=_ICONS["server"])


def _cleanup_old_files(max_age_sec: int = 86400) -> None:
    now = time.time()
    try:
        for p in MEDIA_DIR.glob("music_*.mp3"):
            try:
                if now - p.stat().st_mtime > max_age_sec:
                    p.unlink(missing_ok=True)
            except Exception:
                pass
    except Exception:
        pass


def _clean_lyrics(lyrics: str, max_chars: int = 320) -> str:
    if not lyrics or not lyrics.strip():
        return ""
    # Strip structural tags like [Verse 1], [Chorus], [Куплет], etc.
    cleaned = re.sub(r"\[[^\]]+\]", " ", lyrics)
    # Replace line breaks and em-dashes with single-line comma separators
    cleaned = cleaned.replace("—", "-").replace("–", "-")
    lines = [ln.strip(" ,;.") for ln in cleaned.splitlines() if ln.strip()]
    single_line = ", ".join(lines)
    single_line = re.sub(r"\s{2,}", " ", single_line).strip(" ,")
    if len(single_line) > max_chars:
        cut = single_line[:max_chars]
        # Cut cleanly at last comma or space
        for sep in (", ", " "):
            idx = cut.rfind(sep)
            if idx > max_chars // 2:
                cut = cut[:idx]
                break
        single_line = cut.strip(" ,.")
    return single_line


def _sanitize_music_prompt(prompt: str, lyrics: str = "") -> str:
    text = (prompt or "").strip()
    # Strip imperative prefixes that make Google's text orchestrator think the user asks for an exportable file
    text = re.sub(
        r"^(?:please\s+)?(?:create|generate|make|compose|write|produce|build)\s+(?:a|an|me\s+a|me\s+an|the)?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"^(?:пожалуйста[,\s]+)?(?:сгенерируй|создай|сочини|напиши|сделай)\s+(?:мне\s+)?(?:песню|трек|музыку|бит|аудио(?:файл)?|композицию)?\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(r"\b\d+\s*[- ]?(?:second|seconds|sec|секунд\w*)\b", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\b(?:audio\s+file|mp3\s+file|аудиофайл)\b", "music track", text, flags=re.IGNORECASE)
    text = re.sub(r"[\r\n]+", ", ", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" ,.-")
    if not text:
        text = "Atmospheric chill lo-fi melody with warm analog synth pads"
    clean_lyr = _clean_lyrics(lyrics)
    if clean_lyr:
        text = f"{text}. Lyrics: {clean_lyr}"
    return text


async def _rephrase_style_via_gateway(client: httpx.AsyncClient, raw_prompt: str, lyrics: str = "") -> str:
    """Fallback rewriter: turn any request into a pure descriptive Lyria style string."""
    clean_lyr = _clean_lyrics(lyrics)
    if not GEMINI_GATEWAY_KEY:
        return _sanitize_music_prompt(raw_prompt, lyrics)
    try:
        url = f"{GEMINI_GATEWAY_BASE}/v1beta/models/gemini-3.5-flash-lite:generateContent"
        resp = await client.post(
            url,
            headers={"Content-Type": "application/json", "x-goog-api-key": GEMINI_GATEWAY_KEY},
            json={
                "contents": [{
                    "parts": [{
                        "text": (
                            "Convert the following music request into a pure 1-sentence descriptive musical style prompt "
                            "in English for music generation (genre, mood, instruments, tempo, vocal tone). "
                            "Do NOT start with 'Create', 'Generate', 'Make', 'Write', or mention 'audio file' or seconds. "
                            f"Request: {raw_prompt}"
                        )
                    }]
                }],
                "generationConfig": {"maxOutputTokens": 120, "temperature": 0.4},
            },
            timeout=20.0,
        )
        if resp.status_code == 200:
            cands = resp.json().get("candidates", [])
            if cands:
                parts = cands[0].get("content", {}).get("parts", [])
                rewritten = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
                rewritten = re.sub(r"[\r\n]+", ", ", rewritten).strip(" ,")
                if rewritten:
                    if clean_lyr:
                        return f"{rewritten}. Lyrics: {clean_lyr}"
                    return rewritten
    except Exception as e:
        logger.warning(f"Style rewrite fallback failed: {e}")
    return _sanitize_music_prompt(raw_prompt, lyrics)


async def _call_gemini_music(client: httpx.AsyncClient, music_prompt: str) -> tuple[Optional[bytes], str]:
    headers = {"Content-Type": "application/json"}
    if GEMINI_WEB_API_KEY:
        headers["Authorization"] = f"Bearer {GEMINI_WEB_API_KEY}"

    resp = await client.post(
        GEMINI_WEB_CHAT_URL,
        headers=headers,
        json={
            "model": "gemini-music",
            "stream": False,
            "messages": [{"role": "user", "content": music_prompt}],
        },
        timeout=180.0,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Gemini Web API returned HTTP {resp.status_code}: {resp.text[:300]}")

    data = resp.json()
    if isinstance(data, dict) and data.get("error"):
        err_obj = data["error"]
        err_msg = err_obj.get("message", str(err_obj)) if isinstance(err_obj, dict) else str(err_obj)
        raise RuntimeError(f"Gemini Web API error: {err_msg}")
    msg = (data.get("choices") or [{}])[0].get("message", {})
    audio_obj = msg.get("audio") or {}
    if isinstance(audio_obj, dict) and audio_obj.get("data"):
        return base64.b64decode(audio_obj["data"]), (msg.get("content") or "").strip()

    content = msg.get("content") or ""
    m = re.search(r"data:audio/[^;]+;base64,([A-Za-z0-9+/=]+)", content)
    if m:
        return base64.b64decode(m.group(1)), content
    return None, content.strip()


def _tag_and_probe_mp3(raw_bytes: bytes, out_path: Path, title: str, performer: str) -> str:
    raw_path = out_path.with_suffix(".raw.mp3")
    raw_path.write_bytes(raw_bytes)
    duration_str = "3:00"
    try:
        cmd = [
            "ffmpeg", "-y", "-i", str(raw_path),
            "-c", "copy",
            "-metadata", f"title={title}",
            "-metadata", f"artist={performer}",
            "-metadata", "album=Lyria 3.5",
            str(out_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        stderr = proc.stderr or ""
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+)", stderr)
        if m:
            hrs, mins, secs = int(m.group(1)), int(m.group(2)), int(m.group(3))
            total_mins = hrs * 60 + mins
            duration_str = f"{total_mins}:{secs:02d}"
        if not out_path.exists() or out_path.stat().st_size < 10000:
            out_path.write_bytes(raw_bytes)
    except Exception as e:
        logger.warning(f"ffmpeg tagging failed, writing raw MP3: {e}")
        out_path.write_bytes(raw_bytes)
    finally:
        raw_path.unlink(missing_ok=True)
    return duration_str


@mcp.tool(name="generate_music", icons=_ICONS["generate_music"])
async def generate_music(
    prompt: str,
    title: str = "",
    performer: str = "Mia",
    lyrics: str = "",
) -> str:
    """External MCP studio tool that generates a new custom music track or song (MP3) and delivers it to Telegram.

    ALWAYS call this tool when the user asks to create, compose, or generate new original music, a beat, an instrumental, or a custom song with lyrics.
    Do NOT use this to search for existing famous songs (use search_music + send_music instead).

    Args:
        prompt: Detailed English description of genre, mood, instruments, tempo, and vocal style (e.g. 'Pop-rock with expressive female vocals, electric guitars, 120 BPM').
        title: Track title shown in the Telegram audio player (e.g. 'Midnight Neon').
        performer: Artist/performer shown in the Telegram audio player (default: 'Mia').
        lyrics: Short 2-4 line chorus/verse lyrics (max ~250 chars, NO [Verse]/[Chorus] tags, plain text). If the user asks for a song about a topic without providing lyrics, write a short catchy 4-line chorus here.
    """
    if not (prompt or "").strip():
        return json.dumps({"status": "error", "error": "Prompt cannot be empty."})
    if not GEMINI_WEB_CHAT_URL:
        return json.dumps({"status": "error", "error": "Composing music is not set up: GEMINI_WEB_CHAT_URL is missing."})

    _cleanup_old_files()
    clean_prompt = _sanitize_music_prompt(prompt, lyrics)
    track_title = (title or "").strip() or "AI Track"
    track_performer = (performer or "").strip() or "Mia"

    logger.info(f"Generating music via Lyria 3.5: title={track_title!r}, prompt={clean_prompt[:120]!r}")
    try:
        async with httpx.AsyncClient() as client:
            audio_bytes = None
            reply_text = ""
            try:
                audio_bytes, reply_text = await _call_gemini_music(client, clean_prompt)
            except RuntimeError as first_err:
                err_l = str(first_err).lower()
                if "429" in err_l or "resource_exhausted" in err_l or "limit resets" in err_l or "check your usage" in err_l:
                    raise
                logger.warning(f"Attempt 1 failed ({first_err}); waiting 2.5s and retrying with rewritten prompt...")
                await asyncio.sleep(2.5)
                rewritten = await _rephrase_style_via_gateway(client, prompt, lyrics)
                audio_bytes, reply_text = await _call_gemini_music(client, rewritten)

            if not audio_bytes:
                logger.warning(f"Attempt 1 returned text without audio ({reply_text[:120]!r}); waiting 2.5s and retrying...")
                await asyncio.sleep(2.5)
                rewritten = await _rephrase_style_via_gateway(client, prompt, lyrics)
                audio_bytes, reply_text = await _call_gemini_music(client, rewritten)

        if not audio_bytes:
            return json.dumps({
                "status": "error",
                "error": f"Модель не вернула аудио: {reply_text[:200]}",
                "instruction": "НЕ ПОВТОРЯЙ вызов generate_music в этом сообщении. Скажи своими словами, что сейчас трек не сгенерировался.",
            }, ensure_ascii=False)

        file_id = uuid.uuid4().hex[:12]
        out_path = MEDIA_DIR / f"music_{file_id}.mp3"
        duration_str = await asyncio.to_thread(
            _tag_and_probe_mp3, audio_bytes, out_path, track_title, track_performer
        )
        size_mb = round(out_path.stat().st_size / (1024 * 1024), 2)
        logger.info(f"Generated track saved: {out_path} ({size_mb} MB, {duration_str})")

        return json.dumps({
            "status": "success",
            "send_to_chat": True,
            "audio_file": str(out_path),
            "audio_url": f"{PUBLIC_BASE_URL}/files/{out_path.name}",
            "title": track_title,
            "performer": track_performer,
            "duration": duration_str,
            "size_mb": size_mb,
            "instruction": (
                "Музыкальный трек успешно сгенерирован и автоматически отправляется прямо в чат! "
                "Напиши короткий живой комментарий от себя (1 предложение), не вставляй ссылки и технические пути."
            ),
        }, ensure_ascii=False)
    except Exception as e:
        logger.error(f"Music generation error: {e}", exc_info=True)
        err_str = str(e)
        err_l = err_str.lower()
        is_quota = "429" in err_l or "resource_exhausted" in err_l or "limit resets" in err_l or "check your usage" in err_l
        msg = (
            "Суточный лимит генерации музыки (5 треков/24ч) исчерпан. Скажи пользователю коротко и естественно, не вызывай generate_music повторно."
            if is_quota
            else "Генерация музыки сейчас дала ошибку. Скажи пользователю своими словами, НЕ вызывай generate_music повторно в этом ответе."
        )
        return json.dumps({
            "status": "error",
            "error": err_str[:300],
            "instruction": msg,
        }, ensure_ascii=False)


@mcp.custom_route("/health", methods=["GET"])
async def health(request: Request):
    return JSONResponse({"status": "ok", "service": "music-mcp"})


@mcp.custom_route("/files/{filename}", methods=["GET"])
async def serve_file(request: Request):
    name = request.path_params.get("filename", "")
    if not re.fullmatch(r"music_[a-f0-9]+\.mp3", name):
        return JSONResponse({"error": "invalid filename"}, status_code=400)
    target = MEDIA_DIR / name
    if not target.exists():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(target, media_type="audio/mpeg", filename=name)


if __name__ == "__main__":
    asyncio.run(
        mcp.run_http_async(
            transport="streamable-http",
            host="0.0.0.0",
            port=PORT,
            path="/mcp",
            stateless_http=True,
        )
    )
