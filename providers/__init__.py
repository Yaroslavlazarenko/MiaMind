"""Language model services. Each module translates `core.llm` types to one API.

To add a service, write a module with an LLMProvider and add it to `create`.
"""
from core.llm import LLMProvider

PROVIDERS = ("gemini", "openai", "anthropic")


def create(name: str, config) -> LLMProvider:
    # Imported on demand: an SDK that is not used is not loaded
    if name == "gemini":
        from providers.gemini import GeminiProvider
        return GeminiProvider(config)
    if name == "openai":
        from providers.openai import OpenAIProvider
        return OpenAIProvider(config)
    if name == "anthropic":
        from providers.anthropic import AnthropicProvider
        return AnthropicProvider(config)
    raise ValueError(f"Unknown model provider: {name!r}. Use {', '.join(PROVIDERS)}")
