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
- **Voice channels.** She enters a Discord voice channel, listens and talks through a live model, with her usual tools and memory. She always knows who is speaking, also when several people talk at once, and asks again when she has not understood.
- **Knows when she is meant.** In a voice channel a second live session listens and decides after every speech: is it for Mia, is it not, or has the person only paused in the middle of a sentence? She stays silent when people talk with each other, mutter or are on the phone, and waits for the rest of a sentence that breaks off.
- **Can be interrupted.** Words stop her in the middle of a sentence. After a cough or another noise she goes on where she was.
- **One memory for a server.** In a text channel she knows what was said in the voice channels, and the other way round. What was said in closed channels does not reach open ones.
- **Linked groups.** A Telegram group and a Discord channel can share their context; see below.
- **Music on request.** In a voice channel she finds the song she is asked for and plays it aloud, with a queue, pause, skip, repeat and volume. In a chat she sends it as a file. She composes a new song only when somebody asks for exactly that; this needs one more service, see *Settings*.
- **Background work.** Long tasks run beside the chat, and she goes on answering. An answer that takes more than a minute moves to the background by itself.
- **Long conversations.** Old messages become summaries, recent ones stay word for word.
- **Media.** Photos, PDF, videos, round videos, stickers and TikTok links. Voice is transcribed with Groq Whisper. Only Gemini watches videos; other models get the speech and a note.
- **Voice and pictures.** Voice messages and drawing need a Gemini key, whichever model does the talking.
- **A life of her own.** Every few hours she continues her diary: what she did, from when to when, and what happened. So she has something to tell when you ask what is new, the same in every chat and in voice channels. Old entries become summaries, and she can search the full diary.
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

All variables are described in `.env.example`. The folder `data` is for logs; if it does not belong to the user 1001, Mia runs without a log file. For Mia to read everything in a group, make her an admin or switch off Group Privacy in @BotFather.

A chat in the terminal, without Telegram: `docker compose exec bot python -m clients.console`

## Discord

1. Create an application at [discord.com/developers](https://discord.com/developers/applications). Under *Bot*, switch on **Message Content Intent** and copy the token.
2. Put it into `.env` as `DISCORD_TOKEN` and run `docker compose up -d`.
3. Send Mia an invitation to your server, in Telegram for example. She answers with a link to add her, because Discord does not let bots accept ordinary invitations. Somebody with the right to manage the server opens it once.

After that she comes to a voice channel when she is called: "come to us", or an invitation in another chat. She leaves when she is asked to, after a minute alone, or after 20 minutes of silence without music. A restart ends the call too. Next time she knows when and why she left. She can also come by herself whenever somebody enters a voice channel; a manager of the server asks her for that, and it is off by default.

Voice channels need `GEMINI_API_KEY`; the model and her voice are `LIVE_MODEL` and `LIVE_VOICE`.

During a call Mia keeps two connections to the live model: one talks, the other only decides whether she is meant. Count both if your key has a limit. If the second one fails, she answers without this check.

A song that somebody asks for starts at once; say "next" or "after this one" to put it in the queue.

While she is in a channel, everything said there goes to the live model, and the text of the conversation is kept in the history. Tell the people there.

## One person, several accounts

Tell Mia in a private chat that you know each other from another account and give your username there. She sends a code to that account's private chat, and you type it where you asked. From then on facts, notes and history of these private chats are shared. It works between Telegram and Discord and between two accounts of the same service. Groups never see any of it, and Mia separates the accounts again if you ask.

## Linked groups

A Telegram group and a channel of a Discord server can belong together. So can two groups of the same service.

1. Ask Mia in the first group to link it with another one. She sends you a code in private. In Telegram you have to write to her in private once before that, because bots cannot write first.
2. Type the code in the other group within 15 minutes, in one message that calls her: "Mia, here is the code ABCD2345".

Only people who manage the group can do this: administrators in Telegram, on Discord those with the right to manage the server. This counts on both sides. An administrator who writes anonymously in Telegram has to write under their own name for it.

From then on Mia knows in each group what was said in the other one: the last messages, the history, her notes and the facts about people. Everybody in one group can ask her about the other one, so tell people there. She does not copy messages between the groups.

- A linked text channel brings the open voice channels of its server with it, and a linked voice channel the open text channels. A closed channel is shared only if you link exactly that one. A thread counts as a channel of its own.
- A group can have several links. The groups linked with it do not see each other.
- To undo it, somebody who manages one of the groups asks Mia there to separate it. This removes all links of that group. Every group keeps its own history.

## Settings

Settings live in MongoDB and apply to the next message:

```bash
docker compose exec bot python manage.py show
docker compose exec bot python manage.py set model gemini:gemini-3.8-flash
docker compose exec -T bot python manage.py set system_instruction - < system_instructions.md
docker compose exec -T bot python manage.py set voice_instruction - < voice.md
```

`voice_instruction` is her character in voice channels. Without it she uses `system_instruction` there too, but rules for writing, such as short messages, make her dull when she speaks.

The diary is written by the main model from her character, at most every `proactive.diary_interval_hours` (4) while she is awake. `proactive.diary_enabled false` stops it. First names of people from her chats are kept out of it.

MCP servers are the setting `mcp_servers_config`, or `MCP_SERVERS_CONFIG` in `.env`:

```json
{
  "search": {"url": "https://mcp.exa.ai/mcp", "headers": {"Authorization": "Bearer YOUR_KEY"}, "voice": ["web_search_exa"]},
  "images": {"url": "http://mcp-images:5173/sse", "type": "sse"}
}
```

In a voice channel Mia has only a few tools, because the live model calls what it sees, asked or not. `voice` names the tools of a server that she also has there. Everything else she does there as a background job.

A server that needs files from the chat can mount the volume `gemini_shared_media` at `/tmp/gemini_media`.

Behind a gateway, models can have other names. `MODEL`, `LIGHT_MODEL`, `LIVE_MODEL` and `IMAGE_MODEL` take whatever name it knows.

Composing songs is off by default, because Google's own API is not enough for it. You need an address with the OpenAI chat API that offers the model `gemini-music`. Then put this into `.env` and add `"music": {"url": "http://music-mcp:8012/mcp"}` to the MCP servers:

```env
COMPOSE_PROFILES=songs
GEMINI_WEB_CHAT_URL=https://your-gateway/v1/chat/completions
GEMINI_WEB_API_KEY=...
```

## Data

`./data` on the host holds the logs and, if you want, `cookies.txt`. These are the cookies of a signed-in YouTube account in Netscape format. Only the music connector uses them, because YouTube often refuses downloads from servers without them. Use a spare account.

`scripts/backup.sh DIRECTORY` copies the database and the cookies and keeps the last 14 copies; run it daily from cron.

## When something breaks

- **Restart or crash.** Unanswered messages are kept in the database, and Mia answers them after the start.
- **Hang.** Mia ends herself after two minutes without a sign of life, and Docker starts her again.
- **Serious errors.** If Mia cannot answer, a key or limit fails, or a client is gone, she writes to `OWNER_CHAT` (your Telegram id), once per problem. Everything else is only in the log.
- **She does not understand people in a voice channel.** The log says for every phrase how many seconds of speech came in and how many characters were understood. Many short pieces without text mean that the sound is already broken when it arrives. Headphones instead of speakers help, and so does another microphone if Bluetooth headphones switch to call quality. In Discord, lower the threshold of the microphone or use push-to-talk.
- **She understands people but does not answer.** The log says `is for Mia:` after everything that was understood, then `yes`, `no`, or `more` for a sentence that was not finished. When she is called by name, she always answers.
- **She stops in the middle of a sentence.** `A noise in … stopped Mia for 2.3 s` in the log means that a microphone in the channel picks up noise. The noise suppression of Discord helps.
- **Mia cannot start at all.** `scripts/watch.sh BACKUP_DIRECTORY` tells you instead of her; run it every 5 minutes from cron.

## Tests

```bash
pip install -r requirements.txt pytest
docker run -d --rm -p 27017:27017 --ulimit nofile=64000 mongo:6.0
MONGO_TEST_URI=mongodb://localhost:27017 pytest tests
```

## License

MIT. Thanks to [GeminiMCPRelay](https://github.com/Kirillka999/GeminiMCPRelay.git) for the first MCP relay.
