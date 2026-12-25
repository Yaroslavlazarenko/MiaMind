"""Making pictures small enough for a model."""
import io
from typing import Optional

from PIL import Image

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
