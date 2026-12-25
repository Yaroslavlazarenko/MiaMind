"""Google Gemini, directly or through a gateway with the same API."""
import asyncio
import logging
import threading
import time
from typing import List, Optional

from google import genai
from google.genai import types
from google.genai.types import GenerateContentConfig

from core.llm import LLMProvider, Media, Message, Reply, Request, ToolCall, ToolReturn

logger = logging.getLogger(__name__)

# HTTP status codes that should trigger key rotation
ROTATE_ON_STATUS = {401, 403, 429, 500, 502, 503}
ROTATE_ON_KEYWORDS = [
    "quota", "rate limit", "resource exhausted", "overloaded", "unavailable",
    "permission_denied", "consumer_suspended", "unauthorized"
]

# Transient server errors that should be retried with backoff (even with a single key)
RETRY_ON_STATUS = {500, 502, 503}
RETRY_ON_KEYWORDS = ["internal server error", "bad gateway", "unavailable", "snapshot regeneration"]
MAX_RETRIES_SINGLE_KEY = 2
RETRY_BACKOFF_SECONDS = [0.5, 1.0]


class KeyPool:
    """
    Thread-safe rotating Gemini API key pool.

    On any error matching ROTATE_ON_STATUS or ROTATE_ON_KEYWORDS the manager
    will cycle to the next key, rebuild the client, and retry the request.
    All retries are exhausted before raising the last exception.
    """

    def __init__(self, config):
        self._lock = threading.Lock()
        self._keys: List[str] = config.get_all_api_keys()
        self._base_url: Optional[str] = self._normalize_base_url(config.gemini_base_url)
        self._current_index: int = 0

        if not self._keys:
            raise ValueError("GEMINI_API_KEY is not set")

        self._client = self._build_client(self._keys[self._current_index])
        logger.info(f"Gemini: started with {len(self._keys)} key(s).")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _normalize_base_url(url: Optional[str]) -> Optional[str]:
        """
        Normalize Gemini base URL.
        The google-genai SDK automatically appends '/v1beta' (or '/v1alpha') to the base_url.
        If a user specifies a URL ending in '/v1beta', '/v1alpha', or '/v1', strip it to prevent
        double prefixes like '/v1beta/v1beta/models/...'.
        """
        if not url:
            return None
        url = url.strip().rstrip('/')
        for suffix in ['/v1beta', '/v1alpha', '/v1']:
            if url.endswith(suffix):
                url = url[:-len(suffix)].rstrip('/')
        return url or None

    def _build_client(self, key: str) -> genai.Client:
        http_opts = {"base_url": self._base_url} if self._base_url else None
        return genai.Client(api_key=key, http_options=http_opts)

    def _should_rotate(self, exc: Exception) -> bool:
        """Return True if this exception warrants trying the next key."""
        msg = str(exc).lower()
        # Check for known rate-limit keywords
        if any(kw in msg for kw in ROTATE_ON_KEYWORDS):
            return True
        # Check for HTTP status codes embedded in the exception string
        for code in ROTATE_ON_STATUS:
            if str(code) in msg:
                return True
        return False

    def _is_transient_server_error(self, exc: Exception) -> bool:
        """Return True if this is a transient server error worth retrying with backoff."""
        msg = str(exc).lower()
        if any(kw in msg for kw in RETRY_ON_KEYWORDS):
            return True
        for code in RETRY_ON_STATUS:
            if str(code) in msg:
                return True
        return False

    def _rotate(self) -> bool:
        """
        Advance to the next key. Returns True if a new key was selected,
        False if only one key is available.
        """
        with self._lock:
            if len(self._keys) <= 1:
                return False
            self._current_index = (self._current_index + 1) % len(self._keys)
            new_key = self._keys[self._current_index]
            self._client = self._build_client(new_key)
            logger.info(
                f"Gemini: rotated to key #{self._current_index + 1}/{len(self._keys)}"
            )
            return True

    def update_settings(self, api_key: str, api_keys_str: str, base_url: Optional[str]):
        """
        Dynamically update API keys and base URL if they changed.
        Rebuilds the client transparently if needed.
        """
        keys = [api_key]
        if api_keys_str:
            for k in api_keys_str.split(","):
                k = k.strip()
                if k and k not in keys:
                    keys.append(k)

        # Filter out empty keys
        keys = [k for k in keys if k]
        if not keys:
            return

        normalized_url = self._normalize_base_url(base_url)

        with self._lock:
            changed = False
            if self._keys != keys:
                logger.info(f"Gemini: updating keys pool ({len(self._keys)} -> {len(keys)} keys)")
                self._keys = keys
                self._current_index = min(self._current_index, len(keys) - 1)
                changed = True

            if self._base_url != normalized_url:
                logger.info(f"Gemini: updating base URL ({self._base_url} -> {normalized_url})")
                self._base_url = normalized_url
                changed = True

            if changed:
                self._client = self._build_client(self._keys[self._current_index])

    def generate_content(self, model: str, contents, config: GenerateContentConfig):
        """
        Synchronous wrapper around client.models.generate_content with
        automatic key rotation on retriable errors and backoff retry for
        transient server errors (500, 502, 503).
        """
        last_exc = None
        attempts = len(self._keys)  # try each key at most once per call

        for attempt in range(attempts):
            # For each key, retry transient server errors with backoff
            for retry in range(MAX_RETRIES_SINGLE_KEY):
                try:
                    return self._client.models.generate_content(
                        model=model,
                        contents=contents,
                        config=config,
                    )
                except Exception as exc:
                    last_exc = exc

                    # If it's a transient server error and we have retries left, backoff and retry same key
                    if self._is_transient_server_error(exc) and retry < MAX_RETRIES_SINGLE_KEY - 1:
                        backoff = RETRY_BACKOFF_SECONDS[retry] if retry < len(RETRY_BACKOFF_SECONDS) else RETRY_BACKOFF_SECONDS[-1]
                        logger.warning(
                            f"Gemini: attempt {attempt + 1}/{attempts}, "
                            f"retry {retry + 1}/{MAX_RETRIES_SINGLE_KEY} failed with transient error: {exc}. "
                            f"Retrying in {backoff}s..."
                        )
                        time.sleep(backoff)
                        continue

                    logger.warning(
                        f"Gemini: attempt {attempt + 1}/{attempts} failed with: {exc}"
                    )
                    if self._should_rotate(exc) and self._rotate():
                        break  # break inner retry loop, continue with next key
                    else:
                        raise  # non-retriable error or only one key — re-raise immediately
            else:
                # Inner loop exhausted all retries without success, try next key
                if self._should_rotate(last_exc) and self._rotate():
                    continue
                raise last_exc

        raise last_exc  # all keys exhausted


def _part(part) -> types.Part:
    if isinstance(part, str):
        return types.Part(text=part)
    if isinstance(part, Media):
        return types.Part.from_bytes(data=part.data, mime_type=part.mime)
    if isinstance(part, ToolCall):
        return types.Part(function_call=types.FunctionCall(name=part.name, args=part.args, id=part.id or None))
    if isinstance(part, ToolReturn):
        return types.Part(function_response=types.FunctionResponse(
            name=part.call.name, response=part.response, id=part.call.id or None))
    raise TypeError(f"Unknown message part: {type(part).__name__}")


def _content(message: Message) -> types.Content:
    if message.native and message.native[0] == "gemini":
        return message.native[1]
    return types.Content(role="model" if message.role == "assistant" else "user", parts=[_part(p) for p in message.parts])


class GeminiProvider(LLMProvider):
    name = "gemini"

    def __init__(self, config):
        self._config = config
        self._pool = KeyPool(config)

    def sees(self, mime: str) -> bool:
        return True

    def configure(self, settings: dict) -> None:
        self._pool.update_settings(
            settings.get("gemini_api_key") or self._config.gemini_api_key,
            settings.get("gemini_api_keys") or self._config.gemini_api_keys,
            settings.get("gemini_base_url") or self._config.gemini_base_url)

    async def generate(self, request: Request) -> Reply:
        options: dict = {"temperature": request.temperature}
        if request.system:
            options["system_instruction"] = request.system
        if request.tools:
            options["tools"] = [types.Tool(function_declarations=[
                types.FunctionDeclaration(name=t.name, description=t.description, parameters_json_schema=t.parameters)
                for t in request.tools])]
            options["automatic_function_calling"] = types.AutomaticFunctionCallingConfig(disable=True)
            if not request.use_tools:
                options["tool_config"] = types.ToolConfig(
                    function_calling_config=types.FunctionCallingConfig(mode="NONE"))
        if request.schema:
            options["response_mime_type"] = "application/json"
            options["response_schema"] = request.schema

        # The SDK call blocks, so it runs in a thread
        response = await asyncio.to_thread(
            self._pool.generate_content, request.model, [_content(m) for m in request.messages],
            GenerateContentConfig(**options))
        return self._reply(response, request.model)

    def _reply(self, response, model: str) -> Reply:
        model = getattr(response, "model_version", None) or model
        if not response.candidates:
            feedback = response.prompt_feedback
            reason = str(feedback.block_reason_message or feedback.block_reason) if feedback else None
            return Reply(Message("assistant", []), model=model, blocked=reason, empty=reason is None)
        calls = [ToolCall(c.name, dict(c.args or {}), c.id or "") for c in response.function_calls or [] if c.name]
        content = response.candidates[0].content
        text = "".join(p.text for p in (content.parts if content else None) or [] if p.text and not p.thought)
        # The original goes back with the tool results: it carries the signatures of the model's thoughts
        native = ("gemini", content) if content and content.parts else None
        return Reply(Message("assistant", ([text] if text else []) + calls, native), text, calls, model)
