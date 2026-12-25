"""Pictures for a model: small enough ones, and cards with a name."""
import io
import textwrap
from functools import lru_cache
from typing import Any, Optional

from PIL import Image, ImageDraw, ImageFont

# Longest sides and quality, tried in this order
CLOSE = (((2560, 1440), 85), ((1920, 1080), 85), ((1280, 720), 85))  # to look at closely
RECENT = (((1024, 1024), 75), ((768, 768), 70), ((512, 512), 65))    # just good enough to recognize


def shrink(data: bytes, forms: tuple, max_bytes: int) -> Optional[bytes]:
    """The picture as JPEG in the first of the forms (longest side, quality) that is small enough."""
    picture = Image.open(io.BytesIO(data)).convert("RGB")
    for size, quality in forms:
        copy, out = picture.copy(), io.BytesIO()
        copy.thumbnail(size, Image.Resampling.LANCZOS)
        copy.save(out, format="JPEG", quality=quality)
        if out.tell() <= max_bytes:
            return out.getvalue()
    return None


FONTS = ("DejaVuSans.ttf", "/usr/share/fonts/dejavu-sans-fonts/DejaVuSans.ttf")


def _font(size: int) -> Any:
    for name in FONTS:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            pass
    return ImageFont.load_default(size)  # without Cyrillic


@lru_cache(maxsize=200)
def name_card(name: str, username: str = "", said: str = "", song: str = "", present: str = "") -> bytes:
    """Says who is speaking, for models that cannot be told in words without answering. `said`: what Mia has said just before; `present`: who is there."""
    more = textwrap.wrap(present, 40) + (["", "Перед этим говорила Мия:", *textwrap.wrap(f"«{said[-160:]}»", 40)] if said else []) + (["", *textwrap.wrap(f"Играет музыка: {song[:70]}", 40)] if song else [])
    card = Image.new("RGB", (640, 360 + 38 * len(more)), "#1e1f22")
    draw = ImageDraw.Draw(card)
    draw.text((40, 80), "Сейчас говорит:", font=_font(36), fill="#b5bac1")
    draw.text((40, 145), name, font=_font(54 if len(name) < 17 else 30), fill="white")
    if username:
        draw.text((40, 230), f"@{username}", font=_font(36), fill="#b5bac1")
    for i, line in enumerate(more):
        draw.text((40, 290 + 38 * i), line, font=_font(26), fill="white")
    out = io.BytesIO()
    card.save(out, format="JPEG", quality=85)
    return out.getvalue()
