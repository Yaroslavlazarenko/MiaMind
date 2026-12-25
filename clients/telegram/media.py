"""Downloading files from Telegram and making them small enough for a model."""
import asyncio
import html
import io
import logging
import os
import tempfile
from collections import OrderedDict
from typing import Optional

from aiogram import Bot
from PIL import Image

logger = logging.getLogger(__name__)

MB = 1024 * 1024
MAX_MEDIA_BYTES = int(4.5 * MB)
MAX_PDF_BYTES = 14 * MB
MAX_IMAGE_DOWNLOAD = 15 * MB
MAX_DOWNLOAD = 20 * MB  # Telegram gives bots no larger files

escape = html.escape
_small_images: "OrderedDict[str, bytes]" = OrderedDict()  # pictures of the recent history, asked for with every answer
SMALL_IMAGES_KEPT = 40


async def download(bot: Bot, file_id: str, limit: int) -> Optional[bytes]:
    """The file, or None if it is too large or cannot be loaded."""
    try:
        file = await bot.get_file(file_id)
        if file.file_size and file.file_size > limit:
            logger.warning(f"File of {file.file_size} bytes is over the limit of {limit}")
            return None
        data = (await bot.download_file(file.file_path)).read()
        return data if len(data) <= limit else None
    except Exception as e:
        logger.error(f"Could not download a file: {e}")
        return None


def _shrink(data: bytes, forms: tuple, max_bytes: int) -> Optional[bytes]:
    """The picture as JPEG in the first of the forms (longest side, quality) that is small enough."""
    picture = Image.open(io.BytesIO(data)).convert("RGB")
    for size, quality in forms:
        copy, out = picture.copy(), io.BytesIO()
        copy.thumbnail(size, Image.Resampling.LANCZOS)
        copy.save(out, format="JPEG", quality=quality)
        if out.tell() <= max_bytes:
            return out.getvalue()
    return None


async def _image(bot: Bot, file_id: str, forms: tuple, max_bytes: int) -> Optional[bytes]:
    data = await download(bot, file_id, MAX_IMAGE_DOWNLOAD)
    try:
        return await asyncio.to_thread(_shrink, data, forms, max_bytes) if data else None
    except Exception as e:
        logger.error(f"Could not read a picture: {e}")
        return None


async def image(bot: Bot, file_id: str) -> Optional[bytes]:
    """A picture to look at closely."""
    return await _image(bot, file_id, (((2560, 1440), 85), ((1920, 1080), 85), ((1280, 720), 85)), MAX_MEDIA_BYTES)


async def small_image(bot: Bot, file_id: str) -> Optional[bytes]:
    """A picture from the recent history, just good enough to recognize."""
    if file_id in _small_images:
        _small_images.move_to_end(file_id)
        return _small_images[file_id]
    data = await _image(bot, file_id, (((1024, 1024), 75), ((768, 768), 70), ((512, 512), 65)), 900 * 1024)
    if data:
        _small_images[file_id] = data
        while len(_small_images) > SMALL_IMAGES_KEPT:
            _small_images.popitem(last=False)
    return data


async def sound_of_video(bot: Bot, file_id: str, size: int) -> Optional[bytes]:
    """The sound track of a video that is too large to be watched, as OGG."""
    data = await download(bot, file_id, MAX_DOWNLOAD) if size <= MAX_DOWNLOAD else None
    if not data:
        return None
    with tempfile.TemporaryDirectory() as folder:
        video, sound = os.path.join(folder, "video.mp4"), os.path.join(folder, "sound.ogg")
        with open(video, "wb") as f:
            f.write(data)
        process = await asyncio.create_subprocess_exec(
            "ffmpeg", "-i", video, "-vn", "-acodec", "libopus", "-b:a", "64k", "-y", sound,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        try:
            _, errors = await asyncio.wait_for(process.communicate(), timeout=120)
        except asyncio.TimeoutError:
            process.kill()
            logger.error("ffmpeg took too long to extract the sound")
            return None
        if process.returncode != 0 or not os.path.exists(sound):
            logger.error(f"ffmpeg could not extract the sound: {errors.decode(errors='replace')[-300:]}")
            return None
        with open(sound, "rb") as f:
            return f.read() or None
