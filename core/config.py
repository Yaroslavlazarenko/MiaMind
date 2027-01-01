"""Settings from the environment or `.env`. Many can also be changed while Mia runs, see `manage.py`."""
from typing import List

from pydantic_settings import BaseSettings, SettingsConfigDict


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Where Mia talks and which tools she has, separated by commas. Nothing listed means everything that is set up.
    clients: str = ""
    connectors: str = ""

    bot_token: str = ""      # Telegram
    discord_token: str = ""
    owner_chat: str = ""  # where Mia reports errors: your Telegram id; she must know this chat already

    # `provider:model`, for example `anthropic:claude-opus-5-6`; without a provider it is a Gemini model.
    # The light model decides whether to answer in groups and writes summaries.
    model: str = ""
    light_model: str = ""

    gemini_api_key: str = ""
    gemini_api_keys: str = ""  # more keys, used in turn when one is over its limit
    gemini_base_url: str | None = None
    openai_api_key: str = ""
    openai_base_url: str | None = None
    anthropic_api_key: str = ""
    anthropic_base_url: str | None = None

    # Older names of the two model settings
    gemini_api_model: str = "gemini-3.8-flash"
    gemini_gatekeeper_model: str = "gemini-3.5-flash-lite"

    # Speech in voice channels and in voice messages
    live_model: str = "gemini-live-1"
    live_voice: str = "Fola"
    speech_model: str = ""  # a gateway's own model for short voice messages; without it the live model speaks them
    edge_tts_proxies: str = ""  # tried in turn when the spare voice cannot be reached directly
    image_model: str = "gemini-3.1-flash-image"

    groq_api_key: str = ""  # speech recognition
    exa_api_key: str = ""   # optional web search key (also used for public Telegram group search)
    mcp_servers_config: str = "{}"

    mongo_uri: str = "mongodb://localhost:27017"
    mongo_db_name: str = "gemini_bot"

    def client_names(self) -> List[str]:
        named = [n.strip() for n in self.clients.split(",") if n.strip()]
        return named or [n for n, token in (("telegram", self.bot_token), ("discord", self.discord_token)) if token] or ["telegram"]

    def get_all_api_keys(self) -> List[str]:
        """All Gemini keys without repetitions, the main one first."""
        keys = [self.gemini_api_key] + self.gemini_api_keys.split(",")
        return list(dict.fromkeys(k.strip() for k in keys if k.strip()))
