"""Spoken conversations with the Gemini Live API, directly or through a gateway with the same API."""
import asyncio
import base64
import json
import logging
from typing import Any, Optional

import websockets

from core.live import RATE_IN, Heard, Interrupted, LiveModel, LiveSession, Said, Sound, TurnEnd
from core.llm import ToolCall

logger = logging.getLogger(__name__)

HOST = "https://generativelanguage.googleapis.com"
PATH = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"


class GeminiLive(LiveModel):
    def __init__(self, key: str, base_url: Optional[str], model: str, voice: str):
        base = (base_url or HOST).rstrip("/").removesuffix("/v1beta").removesuffix("/v1")
        self._url = f"{base.replace('http', 'ws', 1)}{PATH}?model={model}"
        self._key, self._model, self._voice = key, model, voice

    async def connect(self, system: str, tools: list, *, auto_vad: bool = False) -> "GeminiSession":
        setup: dict = {
            "model": f"models/{self._model}",
            "generationConfig": {
                "responseModalities": ["AUDIO"],
                "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": self._voice}}}},
            "systemInstruction": {"parts": [{"text": system}]},
            "inputAudioTranscription": {}, "outputAudioTranscription": {},
            # Main session sets speech boundaries manually; Attention can use server-side VAD for real-time reactions
            "realtimeInputConfig": {"automaticActivityDetection": {"disabled": not auto_vad}},
            "contextWindowCompression": {"slidingWindow": {}},
        }
        if tools:
            setup["tools"] = [{"functionDeclarations": [
                {"name": t.name, "description": t.description, "parametersJsonSchema": t.parameters} for t in tools]}]
        ws = await websockets.connect(self._url, additional_headers={"x-goog-api-key": self._key}, open_timeout=20, max_size=None)
        try:
            await ws.send(json.dumps({"setup": setup}, ensure_ascii=False))
            first = json.loads(await asyncio.wait_for(ws.recv(), 20))
            if "setupComplete" not in first:
                raise RuntimeError(f"The live model refused: {str(first)[:300]}")
        except BaseException:
            await ws.close()
            raise
        return GeminiSession(ws)


class GeminiSession(LiveSession):
    def __init__(self, ws: Any):
        self._ws = ws

    async def _send(self, message: dict) -> None:
        await self._ws.send(json.dumps(message, ensure_ascii=False))

    async def hear(self, pcm: bytes) -> None:
        await self._send({"realtimeInput": {"audio": {"data": base64.b64encode(pcm).decode(), "mimeType": f"audio/pcm;rate={RATE_IN}"}}})

    async def begin(self) -> None:
        await self._send({"realtimeInput": {"activityStart": {}}})

    async def see(self, jpeg: bytes) -> None:
        await self._send({"realtimeInput": {"video": {"data": base64.b64encode(jpeg).decode(), "mimeType": "image/jpeg"}}})

    async def end(self) -> None:
        await self._send({"realtimeInput": {"activityEnd": {}}})

    async def tell(self, text: str) -> None:
        await self._send({"clientContent": {"turns": [{"role": "user", "parts": [{"text": text}]}], "turnComplete": True}})

    async def tool_result(self, call: ToolCall, response: dict) -> None:
        # Through text and back: results may contain dates and the like
        clean = json.loads(json.dumps(response, ensure_ascii=False, default=str))
        await self._send({"toolResponse": {"functionResponses": [{"id": call.id, "name": call.name, "response": clean}]}})

    async def events(self):
        async for raw in self._ws:
            message = json.loads(raw)
            if "error" in message:
                raise RuntimeError(f"The live model failed: {str(message['error'])[:300]}")
            if "goAway" in message:
                logger.info("The live connection is about to end")
                return
            for call in (message.get("toolCall") or {}).get("functionCalls") or []:
                yield ToolCall(call["name"], call.get("args") or {}, call.get("id") or "")
            content = message.get("serverContent") or {}
            if content.get("interrupted"):
                yield Interrupted()
            if text := (content.get("inputTranscription") or {}).get("text"):
                yield Heard(text)
            if text := (content.get("outputTranscription") or {}).get("text"):
                yield Said(text)
            for part in (content.get("modelTurn") or {}).get("parts") or []:
                if data := (part.get("inlineData") or {}).get("data"):
                    yield Sound(base64.b64decode(data))
            if content.get("turnComplete"):
                yield TurnEnd()

    async def close(self) -> None:
        await self._ws.close()
