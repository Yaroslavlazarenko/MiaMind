<div align="center">

<img src="docs/screenshots/hero-banner.png" alt="MiaMind — Open-source AI companion for Telegram and Discord voice channels" width="100%" />

# MiaMind

**A self-hosted AI companion for Telegram and Discord with real-time voice channels, Silero VAD, long-term memory, a personal diary, music jukebox, and MCP tools.**

[![CI](https://github.com/Yaroslavlazarenko/MiaMind/actions/workflows/ci.yml/badge.svg)](https://github.com/Yaroslavlazarenko/MiaMind/actions/workflows/ci.yml)
[![Python 3.11](https://img.shields.io/badge/Python-3.11-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-22c55e?style=flat-square)](LICENSE)
[![Docker Compose](https://img.shields.io/badge/Docker-Compose-2496ED?style=flat-square&logo=docker&logoColor=white)](docker-compose.yml)
[![Telegram](https://img.shields.io/badge/Telegram-aiogram_3-26A5E4?style=flat-square&logo=telegram&logoColor=white)](https://core.telegram.org/bots)
[![Discord Voice](https://img.shields.io/badge/Discord-Voice_%2B_DAVE_E2EE-5865F2?style=flat-square&logo=discord&logoColor=white)](https://discord.com/developers/docs/intro)
[![MCP](https://img.shields.io/badge/MCP-HTTP_%2F_SSE-8b5cf6?style=flat-square)](https://modelcontextprotocol.io/)
[![MongoDB](https://img.shields.io/badge/MongoDB-6.0-47A248?style=flat-square&logo=mongodb&logoColor=white)](https://www.mongodb.com/)

[Features](#key-features) · [Architecture](#architecture) · [Quick Start](#quick-start) · [Discord Voice](#discord-voice-channels) · [Configuration](#configuration) · [MCP Setup](#mcp-tools--song-generation)

</div>

---

## Overview

Most chat bots are stateless wrappers around a single prompt. **MiaMind** is built as a persistent companion with a consistent character, scoped long-term memory, an ongoing personal diary, and natural presence in both text chats and live Discord voice channels.

It separates *where* Mia talks (`clients/`), *how* she thinks and remembers (`core/`), *what* she can do (`connectors/`), and *which* model runs behind her (`providers/`). That boundary is enforced by [`tests/test_structure.py`](tests/test_structure.py), so you can add a new client, tool connector, or LLM provider without touching the core.

## Key Features

### Multi-Platform Chat & Live Voice
- **Telegram & Discord (plus terminal console).** Every client with a token runs concurrently against the same core and database. Try Mia locally with `python -m clients.console` without configuring Telegram or Discord.
- **Real-time Discord voice channels with DAVE E2EE.** Mia decrypts Discord transport and end-to-end encrypted (DAVE via `davey`) Opus audio per speaker, decodes to 16 kHz PCM, and speaks via a live voice model (`GeminiLive`) with speaker attribution even when several people talk at once.
- **Per-speaker Silero VAD v5 speech gate.** `SpeechGate` (`clients/discord/ears.py`) filters hiss, clicks, breathing, and room noise using hysteresis thresholds, 64 ms onset confirmation, 320 ms pre-roll, and 320 ms hangover so words are never clipped.
- **Dual-session attention & smart turn-taking.** A second silent live session (`core/attention.py`) evaluates each finished utterance alongside the speaker card and music state, returning `yes` (addressed to Mia), `no` (side talk, phone call, muttering), or `more` (mid-sentence pause). Real speech interrupts Mia mid-sentence; coughs and brief noises let her finish.
- **Noise-tolerant group moderation.** The configured `LIGHT_MODEL` screens group messages before Mia chimes in, avoiding spam while keeping conversations natural.

### Memory, Identity & Continuity
- **Scoped long-term memory.** Stores per-user facts, topic notes, and full searchable chat history (by keyword and date). Old messages compress into summaries while recent context stays verbatim. Private facts stay isolated to the chat where they were shared.
- **Cross-account & cross-group linking.** Users can link Telegram and Discord private accounts via a one-time confirmation code so private memory follows them — invisible to groups. Group admins can similarly link a Telegram group and a Discord channel so Mia shares context without cross-posting messages.
- **Server-wide voice/text continuity.** Open voice channels and open text channels on the same Discord server share context; private/closed channels remain isolated unless explicitly linked.
- **Personal diary.** Every few hours while awake (default: `4h`), Mia writes first-person diary entries covering what she has been up to, summarizing older entries while keeping the full archive searchable. Online chat participants' first names are kept out of diary entries.
- **Proactive initiative & scheduler.** Supports reminders, recurring scheduled tasks, autonomous web research cycles into world memory, and optional proactive check-in messages.

### Media, Voice Messages & Music
- **Music jukebox & smart track picker.** In Discord voice channels, Mia searches YouTube via `yt-dlp`, plays audio aloud with queue, pause, skip, repeat, and volume controls, and uses `LIGHT_MODEL` (`TrackPick`) to select official music tracks while skipping podcasts, reaction videos, and recent repeats. In text chats, she sends tracks as audio files.
- **Multimodal input & output.** Handles photos, PDFs, videos, round videos, stickers, and TikTok links. Voice messages are transcribed via **Groq Whisper (`whisper-large-v3`)**. Videos are analyzed directly with Gemini; other providers receive the transcript and a note.
- **Speech & image generation.** Generates voice messages via Gemini Live speech (with optional gateway `SPEECH_MODEL` and `edge-tts` fallback with SOCKS/HTTP proxy rotation) and images via `IMAGE_MODEL` (Gemini key required for both).
- **MCP tools & optional song composition.** Connects to any external MCP server over HTTP or SSE, with per-server `voice` tool allowlists so live calls stay fast and focused. Includes an optional `music-mcp` server (`COMPOSE_PROFILES=songs`) with standard MCP/tool SVG icons for generating new tracks through an OpenAI-compatible gateway.

### Multi-Provider & Reliability
- **Mix-and-match LLMs.** Supports **Gemini**, **Anthropic**, and **OpenAI** (plus any compatible gateway via `*_BASE_URL`), written as `provider:model`. Use different providers for `MODEL` (main chat) and `LIGHT_MODEL` (group gatekeeping, summaries, track picking).
- **Background jobs.** Long-running tool requests can run asynchronously in the background; any response taking longer than 60 seconds moves automatically to a background job so Mia stays responsive.
- **Crash recovery, watchdog & alerts.** Unanswered messages persist in MongoDB and are resumed after restart. A built-in heartbeat watchdog exits cleanly after 120 seconds of inactivity so Docker restarts the container. Critical errors are sent once per issue to `OWNER_CHAT` with secret redaction.

## Architecture

```mermaid
flowchart TB
    subgraph Clients["clients/ — Chat & Voice Surfaces"]
        TG["Telegram (aiogram 3)"]
        DC["Discord (Text + Voice E2EE)"]
        CON["Terminal Console"]
    end

    subgraph Core["core/ — Agnostic Orchestration Engine"]
        MIA["Mia & Agent Loop"]
        VOICE["VoiceChat · Attention · Floor"]
        MEM["History · WorldMemory · Diary"]
        SCHED["Scheduler · Proactive · Jobs"]
        GATE["Gatekeeper & Toolbox"]
    end

    subgraph Connectors["connectors/ — 15 Modular Toolsets"]
        C1["memory · accounts · groups · history"]
        C2["diary · research · tasks · background"]
        C3["media · voice · images · tiktok"]
        C4["music · jukebox · mcp (HTTP / SSE)"]
    end

    subgraph Providers["providers/ — Swappable Backends"]
        GEM["Google Gemini"]
        ANT["Anthropic Claude"]
        OAI["OpenAI / Compatible"]
        LIVE["Gemini Live + Groq Whisper"]
    end

    DB[("MongoDB 6.0\nmemory · history · diary · settings")]
    MCP["External MCP Servers\n(+ optional music-mcp)"]

    TG & DC & CON --> MIA
    DC -. "DAVE + Opus → Silero VAD" .-> VOICE
    VOICE --> MIA
    MIA --> GATE
    GATE --> C1 & C2 & C3 & C4
    MIA --> MEM
    SCHED --> MIA
    MIA --> GEM & ANT & OAI
    VOICE --> LIVE
    MEM & SCHED --> DB
    C4 -.-> MCP
```

### Enforced Layer Boundaries

`tests/test_structure.py` verifies import isolation via AST inspection:

| Layer | Responsibility | Examples |
|---|---|---|
| `clients/` | Platform transport, formatting, voice I/O | `clients/telegram/`, `clients/discord/`, `clients/console.py` |
| `core/` | Agent loop, memory, diary, attention, scheduler, recovery | `core/mia.py`, `core/agent.py`, `core/voice_chat.py`, `core/attention.py` |
| `connectors/` | `@tool`-decorated capabilities (15 built-in connectors) | `connectors/memory.py`, `connectors/music/aloud.py`, `connectors/mcp.py` |
| `providers/` | LLM, live speech, and transcription adapters | `providers/gemini.py`, `providers/anthropic.py`, `providers/openai.py`, `providers/live.py` |

## Quick Start

### Docker Compose (Recommended)

Requirements: Docker with Compose, a bot token from [@BotFather](https://t.me/BotFather) and/or a Discord bot token, and an API key for at least one LLM provider.

```bash
git clone https://github.com/Yaroslavlazarenko/MiaMind.git
cd MiaMind
cp .env.example .env
```

Edit `.env` with your tokens and model selection (example mixing Anthropic + OpenAI):

```env
BOT_TOKEN=your_telegram_bot_token
OWNER_CHAT=your_telegram_user_id

MODEL=anthropic:claude-opus-5-6
LIGHT_MODEL=openai:gpt-4o
ANTHROPIC_API_KEY=your_anthropic_key
OPENAI_API_KEY=your_openai_key
```

Create the host data directory (container runs as UID `1001`) and start:

```bash
mkdir -p data && sudo chown 1001 data
docker compose up -d --build
```

> **Telegram groups:** Make Mia an admin or disable *Group Privacy* in `@BotFather` so she can read group messages.  
> **Terminal chat (no Telegram/Discord required):** `docker compose exec bot python -m clients.console`

## Discord Voice Channels

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications).
2. Under **Bot**, enable **Message Content Intent** and copy the token.
3. Add `DISCORD_TOKEN=...` (and `GEMINI_API_KEY=...` for live voice) to `.env`, then run `docker compose up -d`.
4. Send Mia a server invite link in chat (e.g. Telegram). She replies with the bot OAuth invite link for a server manager to open once.

**Voice channel behavior:**
- Joins when called (*"come to us"* or invited from another chat), or automatically when someone joins if a server manager enables auto-join (off by default).
- Leaves when asked, after 1 minute alone, or after 20 minutes of silence with no music playing.
- Uses **two** live model connections per active call (one to talk, one silent `Attention` session). Account for both when checking API rate limits; if the attention connection fails, Mia falls back to answering without it.
- In voice calls, only tools marked `in_voice=True` (plus MCP tools listed under `"voice"` in `mcp_servers_config`) are exposed directly to the live model; everything else is delegated to background jobs.
- Music requests start immediately by default; say *"next"* or *"after this one"* to queue.

> **Privacy notice:** While Mia is in a voice channel, spoken audio is streamed to the configured live model and transcripts are saved in chat history. Inform participants before inviting her.

## Cross-Account & Cross-Group Linking

### Link Multiple Accounts for One Person
In a private chat, tell Mia your username on another platform (Telegram or Discord). She sends a confirmation code to that account's private chat. Enter the code in the original chat to share facts, notes, and private history across both accounts. Group chats never see private linked memory, and users can ask Mia to unlink at any time.

### Link Groups Across Platforms
A Telegram group and a Discord channel (or two groups on the same platform) can share context:
1. A group admin/manager asks Mia in the first group to link it. She sends a one-time code via DM (in Telegram, start a private chat with her first).
2. Within 15 minutes, post the code in the second group in a message addressing Mia (e.g. *"Mia, here is the code ABCD2345"*). Both sides require admin / *Manage Server* permission.
3. Open Discord voice channels linked via a text channel share context automatically; private channels are only shared when linked directly. To undo, a manager asks Mia to separate the group.

## Configuration

### Environment Variables (`.env`)

All defaults are defined in [`core/config.py`](core/config.py) and [`.env.example`](.env.example).

| Variable | Description | Default |
|---|---|---|
| `BOT_TOKEN` | Telegram bot token from `@BotFather` | — |
| `DISCORD_TOKEN` | Discord bot token (requires Message Content Intent) | — |
| `CLIENTS` | Comma-separated client list (`telegram`, `discord`, `console`). Empty enables all with tokens | *(auto)* |
| `OWNER_CHAT` | Telegram chat/user ID for critical error alerts | — |
| `MODEL` | Main chat model as `provider:model` (`gemini`, `openai`, `anthropic`) | `gemini:gemini-3.8-flash` |
| `LIGHT_MODEL` | Light model for group screening, summaries, and music track picking | `gemini:gemini-3.5-flash-lite` |
| `GEMINI_API_KEY` | Gemini API key (also used for live voice channels, voice messages, and image gen) | — |
| `GEMINI_API_KEYS` | Extra comma-separated Gemini keys rotated when rate-limited | — |
| `GEMINI_BASE_URL` | Optional Gemini-compatible gateway URL | — |
| `OPENAI_API_KEY` / `OPENAI_BASE_URL` | OpenAI API key and optional compatible gateway URL | — |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_BASE_URL` | Anthropic API key and optional compatible gateway URL | — |
| `LIVE_MODEL` | Live audio model for Discord voice channels and voice messages | `gemini-live-1` |
| `LIVE_VOICE` | Prebuilt voice name for live speech | `Fola` |
| `SPEECH_MODEL` | Optional gateway model for short voice messages (empty uses `LIVE_MODEL`) | — |
| `IMAGE_MODEL` | Image generation model (requires `GEMINI_API_KEY`) | `gemini-3.1-flash-image` |
| `EDGE_TTS_PROXIES` | Comma-separated fallback proxies (e.g. `socks5://host:port`) for `edge-tts` | — |
| `GROQ_API_KEY` | Groq API key for speech-to-text (`whisper-large-v3`) | — |
| `MCP_SERVERS_CONFIG` | JSON object configuring external MCP servers | `{}` |
| `CONNECTORS` | Comma-separated allowlist of connectors (empty enables all 15) | *(all)* |
| `COMPOSE_PROFILES` | Set to `songs` to start the optional `music-mcp` service | — |
| `GEMINI_WEB_CHAT_URL` / `GEMINI_WEB_API_KEY` | OpenAI-compatible chat endpoint offering `gemini-music` (for `music-mcp`) | — |
| `MONGO_DB_NAME` | MongoDB database name | `gemini_bot` |

### Runtime Settings (`manage.py`)

Settings stored in MongoDB apply on the next message with no container restart:

```bash
docker compose exec bot python manage.py show
docker compose exec bot python manage.py get system_instruction > character.md
docker compose exec -T bot python manage.py set system_instruction - < character.md
docker compose exec -T bot python manage.py set voice_instruction - < voice.md
docker compose exec bot python manage.py set model anthropic:claude-opus-5-6
docker compose exec bot python manage.py set proactive.messaging_probability 0.2
docker compose exec bot python manage.py set proactive.diary_enabled false
```

- `voice_instruction` tunes Mia's spoken persona for Discord voice channels (falls back to `system_instruction` if empty).
- `proactive.diary_interval_hours` (default `4`) controls diary frequency while awake.

## MCP Tools & Song Generation

Configure external HTTP or SSE MCP servers in `MCP_SERVERS_CONFIG` (`.env`) or at runtime via `manage.py set mcp_servers_config`:

```json
{
  "search": {
    "url": "https://mcp.exa.ai/mcp",
    "headers": { "Authorization": "Bearer YOUR_KEY" },
    "voice": ["web_search_exa"]
  },
  "images": {
    "url": "http://mcp-images:5173/sse",
    "type": "sse"
  }
}
```

- The optional `"voice"` list specifies which tools from that MCP server should also be exposed inside live Discord voice channels.
- External MCP containers that need chat media files can mount the `gemini_shared_media` Docker volume at `/tmp/gemini_media`.
- **Optional song composition (`music-mcp`):** Set `COMPOSE_PROFILES=songs`, `GEMINI_WEB_CHAT_URL`, and `GEMINI_WEB_API_KEY` in `.env`, then add `"music": {"url": "http://music-mcp:8012/mcp"}` to `MCP_SERVERS_CONFIG`. Exposes `generate_music` (with MCP/tool SVG icons), `/health`, and `/files/{filename}`.

### Built-in Connectors

`memory` · `accounts` · `groups` · `research` · `diary` · `tasks` · `background` · `history` · `media` · `voice` · `images` · `music` · `jukebox` · `tiktok` · `mcp`

## Operations, Backups & Troubleshooting

- **Runtime data (`./data`):** Holds logs (`mia.log`) and optional `cookies.txt` (Netscape format, used only by the `yt-dlp` music connector — use a spare YouTube account).
- **Automated backups:** `scripts/backup.sh /path/to/backups` dumps MongoDB (`mongodump --archive --gzip`) and copies `cookies.txt`, keeping the last 14 archives. Schedule daily via cron.
- **External health watchdog:** `scripts/watch.sh /path/to/backups` checks container health, crash loops, and backup freshness, restarting hung containers and alerting `OWNER_CHAT`. Schedule every 5 minutes via cron.
- **Voice diagnostics:**
  - *Broken audio / missed words:* Check log entries showing speech duration vs. transcribed characters. Many short empty chunks usually indicate headset/Bluetooth call-profile issues or high mic noise.
  - *Heard but didn't answer:* Look for `is for Mia:` (`yes` / `no` / `more`) in `mia.log`. Saying Mia's name always triggers a reply.
  - *Cut off mid-sentence:* `A noise in … stopped Mia for … s` means background mic noise triggered barge-in; enable Discord noise suppression.

### Running Tests

```bash
pip install -r requirements.txt pytest
docker run -d --rm -p 27017:27017 --ulimit nofile=64000 mongo:6.0
MONGO_TEST_URI=mongodb://localhost:27017 pytest tests
```

## Related Projects

- [ai-web-client](https://github.com/Yaroslavlazarenko/ai-web-client) — Local-first BYOK AI chat UI (Vue 3, TypeScript) with MCP tool support.
- [UtilityHubAPI](https://github.com/Yaroslavlazarenko/UtilityHubAPI) — Self-hosted FastAPI utility hub for AI frontends (STT, TTS, YouTube subtitles, OAuth).

## Security & Privacy

- **Zero secrets in git.** Keep API keys, bot tokens, `cookies.txt`, and `MCP_SERVERS_CONFIG` tokens strictly inside `.env` / MongoDB / `./data` (all excluded by `.gitignore` and `.dockerignore`).
- **Non-root container.** The Docker image runs as UID `1001` with `music-mcp` bound to `127.0.0.1:8012` only.
- **Redacted error alerts.** Error notifications sent to `OWNER_CHAT` strip configured keys, tokens, and MCP configuration strings before delivery.
- **Private context isolation.** Private memory is never leaked to groups, closed Discord channels stay isolated from open ones, and diary entries exclude online users' first names.

## License

Released under the [MIT License](LICENSE). Thanks to [GeminiMCPRelay](https://github.com/Kirillka999/GeminiMCPRelay.git) for the first MCP relay.
