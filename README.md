[🇬🇧 English](README.md) | [🇷🇺 Русский](README.ru.md) | [🇺🇦 Українська](README.uk.md)

# Mia

Mia is a chat companion with a character of her own. She remembers people, sees photos and videos, listens to voice messages and answers with text, voice, pictures or music. She lives in Telegram, but Telegram is only one of her clients: the same core can talk anywhere.

## Architecture

```
clients/      telegram/, console.py          where Mia talks
   │
core/         mia.py, agent.py, scheduler.py  how she thinks and remembers
   │
connectors/   memory, tasks, music, mcp, …   what she can do
providers/    gemini, openai, anthropic      which model she uses
```

The core knows nothing about Telegram, about particular tools or about a particular model. A test (`tests/test_structure.py`) keeps it that way.

| To add | Write | Example |
|---|---|---|
| a place to talk: Discord, a website | a `ChatClient` in `clients/` | `clients/console.py` |
| a tool | a method with `@tool` in a `Connector` in `connectors/` | `connectors/tasks.py` |
| a model service | an `LLMProvider` in `providers/` | `providers/openai.py` |

## What she can do

- **Any model.** Gemini, GPT and Claude, also through gateways with the same API. The main and the light model can come from different services.
- **Groups without spam.** The light model reads every group message and decides whether Mia should answer.
- **Memory.** Facts about people, personal notes and the full history, with search by words and dates. A private fact stays in the chat where it was told.
- **Long conversations.** Old messages become summaries, recent ones stay word for word.
- **Media.** Photos, PDF, videos, round videos, stickers and TikTok links. Voice is transcribed with Groq Whisper. Only Gemini watches videos; other models get the speech and a note.
- **Voice, pictures, music.** Voice messages and drawing need a Gemini key, whichever model does the talking.
- **Initiative.** Reminders and repeated tasks, her own reading on the web, and sometimes a first message.
- **MCP.** Tools of any MCP server over HTTP or SSE.

## Quick start

You need Docker with Compose, a token from [@BotFather](https://t.me/BotFather) and a key for at least one model service.

```bash
git clone https://github.com/Yaroslavlazarenko/MiaMind.git
cd MiaMind
cp .env.example .env
```

```env
BOT_TOKEN=...
OWNER_CHAT=...
MODEL=anthropic:claude-opus-5-6
LIGHT_MODEL=openai:gpt-4o
ANTHROPIC_API_KEY=...
OPENAI_API_KEY=...
```

```bash
mkdir -p data && sudo chown 1001 data
docker compose up -d --build
```

All variables are described in `.env.example`. For Mia to read everything in a group, make her an admin or switch off Group Privacy in @BotFather.

A chat in the terminal, without Telegram: `docker compose exec bot python -m clients.console`

## Settings

Settings live in MongoDB and apply to the next message:

```bash
docker compose exec bot python manage.py show
docker compose exec bot python manage.py set model gemini:gemini-3.5-flash
docker compose exec -T bot python manage.py set system_instruction - < system_instructions.md
```

MCP servers are the setting `mcp_servers_config`, or `MCP_SERVERS_CONFIG` in `.env`:

```json
{
  "search": {"url": "https://mcp.exa.ai/mcp", "headers": {"Authorization": "Bearer YOUR_KEY"}},
  "images": {"url": "http://mcp-images:5173/sse", "type": "sse"}
}
```

A server that needs files from the chat can mount the volume `gemini_shared_media` at `/tmp/gemini_media`.

## Data

`./data` on the host holds the logs and, if you want, `cookies.txt`. These are the cookies of a signed-in YouTube account in Netscape format. Only the music connector uses them, because YouTube often refuses downloads from servers without them. Use a spare account.

`scripts/backup.sh DIRECTORY` copies the database and the cookies and keeps the last 14 copies; run it daily from cron.

## When something breaks

- **Restart or crash.** Unanswered messages are kept in the database, and Mia answers them after the start.
- **Hang.** Mia ends herself after two minutes without a sign of life, and Docker starts her again.
- **Errors.** Mia writes to `OWNER_CHAT` (your Telegram id), once per problem.
- **Mia cannot start at all.** `scripts/watch.sh BACKUP_DIRECTORY` tells you instead of her; run it every 5 minutes from cron.

## Tests

```bash
pip install -r requirements.txt pytest
docker run -d --rm -p 27017:27017 --ulimit nofile=64000 mongo:6.0
MONGO_TEST_URI=mongodb://localhost:27017 pytest tests
```

## License

MIT. Thanks to [GeminiMCPRelay](https://github.com/Kirillka999/GeminiMCPRelay.git) for the first MCP relay.
