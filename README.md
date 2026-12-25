# Mia

Mia is a chat companion with a character of her own. She remembers people, sees photos and videos, listens to voice messages and answers with text, voice, pictures or music. She lives in Telegram and Discord, where she also talks in voice channels. Both are only clients: the same core can talk anywhere.

## Architecture

```
clients/      telegram/, discord/, console.py where Mia talks
   │
core/         mia.py, agent.py, scheduler.py  how she thinks and remembers
   │
connectors/   memory, tasks, music, mcp, …   what she can do
providers/    gemini, openai, anthropic      which model she uses, for text and for live speech
```

The core knows nothing about Telegram, about particular tools or about a particular model. A test (`tests/test_structure.py`) keeps it that way.

| To add | Write | Example |
|---|---|---|
| a place to talk: WhatsApp, a website | a `ChatClient` in `clients/` | `clients/console.py` |
| a tool | a method with `@tool` in a `Connector` in `connectors/` | `connectors/tasks.py` |
| a model service | an `LLMProvider` in `providers/` | `providers/openai.py` |
| a model for spoken conversations | a `LiveModel` in `providers/` | `providers/live.py` |

## What she can do

- **Any model.** Gemini, GPT and Claude, also through gateways with the same API. The main and the light model can come from different services.
- **Groups without spam.** The light model reads every group message and decides whether Mia should answer.
- **Memory.** Facts about people, personal notes and the full history, with search by words and dates. A private fact stays in the chat where it was told.
- **One person, several accounts.** Telegram and Discord accounts of the same person can share the private memory; see below.
- **Voice channels.** She enters a Discord voice channel, listens and talks through a live model, with her usual tools and memory. People can interrupt her, and she asks again when she has not understood.
- **One memory for a server.** In a text channel she knows what was said in the voice channels, and the other way round. What was said in closed channels does not reach open ones.
- **Music on request.** In a voice channel she finds the song she is asked for and plays it aloud, with a queue, pause, skip, repeat and volume. In a chat she sends it as a file. She composes a new song only when somebody asks for exactly that.
- **Background work.** Long tasks run beside the chat, and she goes on answering. An answer that takes more than a minute moves to the background by itself.
- **Long conversations.** Old messages become summaries, recent ones stay word for word.
- **Media.** Photos, PDF, videos, round videos, stickers and TikTok links. Voice is transcribed with Groq Whisper. Only Gemini watches videos; other models get the speech and a note.
- **Voice and pictures.** Voice messages and drawing need a Gemini key, whichever model does the talking.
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

## Discord

1. Create an application at [discord.com/developers](https://discord.com/developers/applications). Under *Bot*, switch on **Message Content Intent** and copy the token.
2. Put it into `.env` as `DISCORD_TOKEN` and run `docker compose up -d`.
3. Send Mia an invitation to your server, in Telegram for example. She answers with a link to add her, because Discord does not let bots accept ordinary invitations. Somebody with the right to manage the server opens it once.

After that she comes to a voice channel when she is called: "come to us", or an invitation in another chat. She leaves when she is asked to, after a minute alone, or after 20 minutes of silence without music. A restart ends the call too. Next time she knows when and why she left. She can also come by herself whenever somebody enters a voice channel; a manager of the server asks her for that, and it is off by default.

Voice channels need `GEMINI_API_KEY`; the model and her voice are `LIVE_MODEL` and `LIVE_VOICE`.

A song that somebody asks for starts at once; say "next" or "after this one" to put it in the queue.

While she is in a channel, everything said there goes to the live model, and the text of the conversation is kept in the history. Tell the people there.

## One person, several accounts

Tell Mia in a private chat that you know each other from another account and give your username there. She sends a code to that account's private chat, and you type it where you asked. From then on facts, notes and history of these private chats are shared. It works between Telegram and Discord and between two accounts of the same service. Groups never see any of it, and Mia separates the accounts again if you ask.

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
- **Serious errors.** If Mia cannot answer, a key or limit fails, or a client is gone, she writes to `OWNER_CHAT` (your Telegram id), once per problem. Everything else is only in the log.
- **She does not understand people in a voice channel.** The log says for every phrase how many seconds of speech came in and how many characters were understood. Many short pieces without text mean that the sound is already broken when it arrives. Headphones instead of speakers help, and so does another microphone if Bluetooth headphones switch to call quality. In Discord, lower the threshold of the microphone or use push-to-talk.
- **Mia cannot start at all.** `scripts/watch.sh BACKUP_DIRECTORY` tells you instead of her; run it every 5 minutes from cron.

## Tests

```bash
pip install -r requirements.txt pytest
docker run -d --rm -p 27017:27017 --ulimit nofile=64000 mongo:6.0
MONGO_TEST_URI=mongodb://localhost:27017 pytest tests
```

## License

MIT. Thanks to [GeminiMCPRelay](https://github.com/Kirillka999/GeminiMCPRelay.git) for the first MCP relay.
