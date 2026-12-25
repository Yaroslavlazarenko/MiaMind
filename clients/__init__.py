"""Places where Mia talks to people. Each one is a `ChatClient` (see `core/client.py`).

To add one, write a module with a client and add it to `create`; `clients/console.py` is the smallest example.
"""


def create(name: str, config, mia, transcription):
    if name == "telegram":
        from clients.telegram import TelegramClient
        return TelegramClient(config, mia, transcription)
    if name == "discord":
        from clients.discord import DiscordClient
        return DiscordClient(config, mia, transcription)
    if name == "console":
        from clients.console import ConsoleClient
        return ConsoleClient(mia)
    raise ValueError(f"Unknown client: {name!r}. Use telegram, discord or console")
