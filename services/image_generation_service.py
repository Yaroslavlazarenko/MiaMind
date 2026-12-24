import logging
import asyncio
import base64
import json
from typing import Optional
import httpx
from core.config import Config

logger = logging.getLogger(__name__)

SUPPORTED_ASPECT_RATIOS = {
    "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4",
    "9:16", "16:9", "21:9", "1:4", "4:1", "1:8", "8:1",
}

ASPECT_RATIO_ALIASES = {
    "square": "1:1",
    "квадрат": "1:1",
    "квадратный": "1:1",
    "квадратное": "1:1",
    "аватарка": "1:1",
    "аватар": "1:1",
    "avatar": "1:1",
    "vertical": "9:16",
    "portrait": "9:16",
    "вертикальный": "9:16",
    "вертикальное": "9:16",
    "обои": "9:16",
    "сторис": "9:16",
    "story": "9:16",
    "stories": "9:16",
    "wallpaper": "9:16",
    "phone": "9:16",
    "horizontal": "16:9",
    "widescreen": "16:9",
    "wide": "16:9",
    "landscape": "16:9",
    "широкий": "16:9",
    "широкое": "16:9",
    "горизонтальный": "16:9",
    "горизонтальное": "16:9",
    "ultrawide": "21:9",
    "ультраширокий": "21:9",
    "баннер": "21:9",
    "banner": "21:9",
}

IMAGE_SIZE_ALIASES = {
    "512": "512",
    "512px": "512",
    "0.5k": "512",
    "1k": "1K",
    "2k": "2K",
    "4k": "4K",
}


def _normalize_aspect_ratio(aspect_ratio: Optional[str]) -> Optional[str]:
    raw = (aspect_ratio or "").strip().lower()
    if not raw or raw == "auto":
        return None
    if raw in SUPPORTED_ASPECT_RATIOS:
        return raw
    if raw in ASPECT_RATIO_ALIASES:
        return ASPECT_RATIO_ALIASES[raw]
    logger.warning(f"Unsupported aspect_ratio='{aspect_ratio}', omitting imageConfig.aspectRatio")
    return None


def _normalize_image_size(image_size: Optional[str]) -> Optional[str]:
    raw = (image_size or "").strip().lower()
    if not raw or raw == "auto":
        return None
    if raw in IMAGE_SIZE_ALIASES:
        return IMAGE_SIZE_ALIASES[raw]
    logger.warning(f"Unsupported image_size='{image_size}', omitting imageConfig.imageSize")
    return None


class ImageGenerationService:
    def __init__(self, config: Optional[Config] = None):
        self.config = config or Config()
        self.base_url = (self.config.gemini_base_url or "http://172.17.0.1:8080").rstrip("/")
        self.api_key = self.config.gemini_api_key or "REMOVED"
        self.model_name = "gemini-image"

    async def generate_image(
        self,
        prompt: str,
        reference_bytes: Optional[bytes | list[bytes]] = None,
        aspect_ratio: str = "auto",
        image_size: str = "auto",
    ) -> bytes:
        """Generate image using Google gemini-3.1-flash-image via internal proxy.
        Supports text-to-image, image-to-image (with reference photo), exact aspect ratios, and resolution tiers.
        """
        clean_prompt = prompt.strip()
        if not clean_prompt:
            raise ValueError("Prompt cannot be empty for image generation.")

        resolved_ar = _normalize_aspect_ratio(aspect_ratio)
        resolved_size = _normalize_image_size(image_size)

        image_config: dict[str, str] = {}
        if resolved_ar:
            image_config["aspectRatio"] = resolved_ar
        if resolved_size:
            image_config["imageSize"] = resolved_size

        url = f"{self.base_url}/v1beta/models/{self.model_name}:generateContent"
        headers = {
            "Content-Type": "application/json",
            "x-goog-api-key": self.api_key,
            "x-api-key": self.api_key
        }

        parts = []
        if reference_bytes:
            ref_list = reference_bytes if isinstance(reference_bytes, list) else [reference_bytes]
            for r_bytes in ref_list:
                ref_b64 = base64.b64encode(r_bytes).decode("utf-8")
                parts.append({
                    "inlineData": {
                        "mimeType": "image/jpeg",
                        "data": ref_b64
                    }
                })
            logger.info(
                f"Generating Image-to-Image with {len(ref_list)} reference image(s) "
                f"[imageConfig={image_config or 'default'}]: {clean_prompt[:60]}..."
            )
        else:
            logger.info(
                f"Generating Text-to-Image [imageConfig={image_config or 'default'}]: {clean_prompt[:60]}..."
            )

        parts.append({"text": clean_prompt})
        body: dict = {"contents": [{"parts": parts}]}
        if image_config:
            body["generationConfig"] = {"imageConfig": image_config}

        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(url, json=body, headers=headers)
            if resp.status_code != 200:
                error_msg = f"Image generation failed with status {resp.status_code}: {resp.text[:300]}"
                logger.error(error_msg)
                raise Exception(error_msg)

            data = resp.json()
            candidates = data.get("candidates", [])
            if not candidates:
                raise Exception("No candidates returned from image generation model.")

            first_parts = candidates[0].get("content", {}).get("parts", [])
            for part in first_parts:
                if "inlineData" in part and "data" in part["inlineData"]:
                    img_b64 = part["inlineData"]["data"]
                    return base64.b64decode(img_b64)

            text_resp = first_parts[0].get("text") if first_parts else "No image data in response"
            raise Exception(f"Model returned text instead of image: {text_resp[:200]}")

_image_generation_service = None

def get_image_generation_service() -> ImageGenerationService:
    global _image_generation_service
    if _image_generation_service is None:
        _image_generation_service = ImageGenerationService()
    return _image_generation_service
