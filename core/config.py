"""Settings from the environment or `.env`. Many can also be changed while Mia runs, see `manage.py`."""
from typing import List

from pydantic_settings import BaseSettings, SettingsConfigDict


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Where Mia talks and which tools she has, separated by commas. No connectors listed means all of them.
    clients: str = "telegram"
    connectors: str = ""

    bot_token: str = ""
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
    gemini_api_model: str = "gemini-3.5-flash"
    gemini_gatekeeper_model: str = "gemini-3.1-flash-lite"

    groq_api_key: str = ""  # speech recognition
    mcp_servers_config: str = "{}"

    mongo_uri: str = "mongodb://localhost:27017"
    mongo_db_name: str = "gemini_bot"

    def get_all_api_keys(self) -> List[str]:
        """All Gemini keys without repetitions, the main one first."""
        keys = [self.gemini_api_key] + self.gemini_api_keys.split(",")
        return list(dict.fromkeys(k.strip() for k in keys if k.strip()))
