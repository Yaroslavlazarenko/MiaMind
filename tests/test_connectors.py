import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import connectors
from conftest import FakeLLM, needs_mongo, say, with_mia
from connectors.history import History
from connectors.mcp import MCP, _take_audio
from connectors.memory import Memory, check_date
from connectors.research import Research
from connectors.tasks import Tasks
from core import clock
from core.config import Config
from core.gatekeeper import Gatekeeper
from core.tools import Context, Person, Toolbox, run_tool
from core.world_memory import WorldMemory

OLYA = Person(7, "Оля")


def use(make, *calls, replies=(), before=None):
    """Run tools one after another: (their responses, the prompt of the connector afterwards)."""
    async def scenario(mia, client):
        connector = make(mia)
        chat = await mia.open_chat(7, False, person=OLYA)
        if before:
            await before(mia.db)
        ctx = mia.context(chat, client, sender=OLYA, chat_title="Private Chat")
        tools = {t.name: t for t in await connector.tools()}
        return [(await run_tool(tools, ctx, name, args)).response for name, args in calls], await connector.prompt(ctx)
    return with_mia(scenario, *replies)


@needs_mongo
def test_facts():
    contradiction = say(json.dumps({"has_contradiction": True, "contradicted_fact": "любит кофе"}))
    coffee = {"user_id": "7", "fact": "не любит кофе"}
    results, prompt = use(
        lambda mia: Memory(mia.gatekeeper), ("save_user_fact", {"user_id": 7, "fact": "любит кофе", "category": "preference"}),
        ("save_user_fact", coffee), ("save_user_fact", {**coffee, "confirmed": True}), ("get_user_facts", {"user_id": 7}),
        ("save_user_fact", {**coffee, "expires_at": "2026-02-30"}), ("save_memory", {"topic": "Кот", "content": "Рыжий"}),
        ("recall_memory", {"topic": "Кот"}), ("recall_memory", {"topic": "Собака"}), replies=[contradiction])
    assert "result" in results[0] and results[1]["contradiction_detected"] and "result" in results[2]
    assert len(results[3]["facts"]) == 1 and "не любит кофе" in results[3]["facts"][0]
    assert "2026-02-28" in results[4]["error"] and results[6]["content"] == "Рыжий" and "error" in results[7]
    assert "не любит кофе" in prompt and "- **Кот**" in prompt


@needs_mongo
def test_tasks():
    async def scenario(mia, client):
        tools = {t.name: t for t in await Tasks().tools()}
        ctx = mia.context(await mia.open_chat(7, False, person=OLYA), client, sender=OLYA)

        async def call(name, **args):
            return (await run_tool(tools, ctx, name, args)).response
        made = await call("schedule_task", task_description="вода", is_recurring=True, interval_minutes="5")
        prompt = await Tasks().prompt(ctx)
        await call("edit_scheduled_task", task_id=made["task_id"], new_interval_minutes=10, new_description="чай")
        listed = await call("list_scheduled_tasks")
        return made, prompt, listed, await call("delete_scheduled_task", task_id=made["task_id"]), await call("delete_scheduled_task", task_id="x")
    made, prompt, listed, deleted, unknown = with_mia(scenario)
    assert made["interval_minutes"] == 30 and made["task_id"] in prompt
    assert listed["tasks"][0]["description"] == "чай" and listed["tasks"][0]["creator"] == "Оля"
    assert "result" in deleted and "error" in unknown


@needs_mongo
def test_history_by_date():
    async def fill(db):
        now = datetime.utcnow()
        for i, (days, text) in enumerate([(400, "самое первое"), (40, "про кота"), (1, "вчера"), (0, "сегодня")]):
            await db.messages.insert_one({"chat_id": 7, "role": "user", "text": text, "message_id": i, "date": now - timedelta(days=days)})
    day = (clock.now() - timedelta(days=40)).strftime("%Y-%m-%d")
    (first, on_day, yesterday, today, wrong, found), _ = use(
        lambda mia: History(), ("get_history_by_date", {"from_start": True, "limit": 2}), ("get_history_by_date", {"date": day}),
        ("get_history_by_date", {"days_ago": 1}), ("get_history_by_date", {}), ("get_history_by_date", {"date": "май"}),
        ("search_history", {"query": "кота"}), before=fill)
    assert [line.split(": ")[-1] for line in first["history"]] == ["самое первое", "про кота"]
    assert len(on_day["history"]) == 1 and "про кота" in on_day["history"][0]
    assert "вчера" in yesterday["history"][0] and "сегодня" in today["history"][0] and "error" in wrong
    assert len(found["matches"]) == 1


@needs_mongo
def test_research_notes():
    async def scenario(mia, client):
        memory = WorldMemory(mia.db, mia.gatekeeper)
        await memory.add_entry("Космос", "Нашли планету")
        connector, ctx = Research(memory), mia.context(await mia.open_chat(7, False, person=OLYA), client, sender=OLYA)
        await run_tool({t.name: t for t in await connector.tools()}, ctx, "queue_research_topic", {"search_query": "q", "topic_label": "t"})
        return await connector.prompt(ctx), await mia.db.get_all_queued_research_topics()
    prompt, queued = with_mia(scenario)
    assert "Нашли планету" in prompt and len(queued) == 1


def test_check_date():
    assert check_date("") is None and check_date(" 2026-12-01 ") == "2026-12-01"
    with pytest.raises(ValueError, match="2026-12-31"):
        check_date("2026-13-40")


def test_all_tools_are_described_and_names_differ():
    config = Config(_env_file=None, gemini_api_key="k")
    llm = FakeLLM()
    made = connectors.create(connectors.Services(config, None, llm, None, None, Gatekeeper(llm, Toolbox([])), None))
    assert [c.name for c in made] == list(connectors.FACTORIES)
    tools = [t for c in made if c.name != "mcp" for t in asyncio.run(c.tools())]
    assert len({t.name for t in tools}) == len(tools) == 33 and all(len(t.spec.description) > 40 for t in tools)
    assert {t.name for t in tools if t.read_only} == {"search_history", "get_history_by_date"}


def test_choice_of_connectors():
    config = Config(_env_file=None, gemini_api_key="", connectors="history, images")
    made = connectors.create(connectors.Services(config, None, None, None, None, None, None))
    assert [c.name for c in made] == ["history"]  # drawing needs a key and is left out
    config.connectors = "histori"
    with pytest.raises(ValueError, match="histori"):
        connectors.create(connectors.Services(config, None, None, None, None, None, None))


def test_audio_from_mcp(tmp_path):
    sound = tmp_path / "a.mp3"
    sound.write_bytes(b"x")
    response = {"result": {"result": json.dumps({"send_to_chat": True, "audio_file": str(sound), "title": "Песня"})}}
    audio, = _take_audio(response)
    assert audio.path == str(sound) and audio.generated and response["result"] == {"title": "Песня"}
    missing, = _take_audio({"result": {"send_to_chat": True, "audio_file": "/nope", "audio_url": "http://x/a.mp3"}})
    assert missing.url and not missing.path
    assert _take_audio({"result": "текст"}) == [] and _take_audio({"error": "x"}) == []


def test_mcp_server_is_used_restarted_and_reconnected():
    """A real MCP server on this machine that is stopped and started again."""
    import uvicorn
    from fastmcp import FastMCP

    def serve():
        app = FastMCP("t")

        @app.tool
        def web_search(query: str) -> dict:
            """Search."""
            return {"found": query}

        @app.tool
        def ask_gemini(q: str) -> str:
            """Slow."""
            raise ValueError("не сегодня")
        return uvicorn.Server(uvicorn.Config(app.http_app(), port=8765, log_level="error"))

    class Settings:
        async def get_system_settings(self):
            return {"mcp_servers_config": json.dumps({"Web": {"url": "http://127.0.0.1:8765/mcp", "voice": ["web_search"]}, "Off": {"url": "http://127.0.0.1:1/mcp"}})}

    async def scenario():
        connector = MCP(Config(_env_file=None), Settings())
        results = []
        for _ in range(2):
            server = serve()
            task = asyncio.create_task(server.serve())
            while not server.started:
                await asyncio.sleep(0.02)
            tools = {t.name: t for t in await connector.tools()}
            results += [tools, (await run_tool(tools, None, "web_search", {"query": "кот"})).response,
                        (await run_tool(tools, None, "ask_gemini", {"q": ""})).response]
            server.should_exit = server.force_exit = True
            await task
        await connector.close()
        return results
    tools, first, error, _, second, _ = asyncio.run(asyncio.wait_for(scenario(), 40))
    assert first == second == {"result": {"found": "кот"}} and "не сегодня" in error["error"]
    assert tools["web_search"].web and tools["web_search"].in_chat and not tools["ask_gemini"].in_chat
    assert tools["web_search"].in_voice and not tools["ask_gemini"].in_voice


def test_few_tools_in_a_voice_channel():
    """The live model calls what it sees, asked or not: every tool here has to be worth it."""
    llm = FakeLLM()
    made = connectors.create(connectors.Services(Config(_env_file=None, gemini_api_key="k"), None, llm, None, None, Gatekeeper(llm, Toolbox([])), None))
    assert {t.name for c in made if c.name != "mcp" for t in asyncio.run(c.tools()) if t.in_voice} == {
        "save_user_fact", "search_history", "search_diary", "start_background_job", "play_music", "control_music"}


@needs_mongo
def test_what_she_reads_in_a_voice_channel():
    async def scenario(mia, client):
        await mia.db.db["world_memory"].delete_many({})
        chat = await mia.open_chat("fake:v", True)
        memory = WorldMemory(mia.db, None)
        await memory.add_entry("Маяки", "Самый высокий стоит в Джидде.")
        for aloud in (False, True):
            text = await Research(memory).prompt(mia.context(chat, client, aloud=aloud))
            assert "Джидде" in text and ("queue_research_topic" in text) != aloud
    with_mia(scenario)


def test_music_aloud(monkeypatch):
    from connectors.music.aloud import Jukebox

    class Stage:
        songs, done, vol = [], [], 40

        def add(self, song, at_once):
            self.songs.append((song.title, at_once))
            return len(self.songs) - 1

        def volume(self, percent):
            self.vol = percent
            self.done.append(("volume", percent))

        def status(self):
            return {"playing": self.songs[0][0] if self.songs else None, "volume_percent": self.vol}

        def __getattr__(self, name):
            return lambda *args: self.done.append((name, *args)) or True

    async def download(track_id=None, query=None, as_mp3=True):
        await asyncio.sleep(0.1 if query == "slow" else 0)
        return ("", "", "") if query == "nothing" else ("/tmp/a.mp3", query, "x")

    async def scenario():
        stages, stage, jukebox = [], Stage(), Jukebox()
        jukebox._service.download_track = download
        tools = {t.name: t for t in await jukebox.tools()}
        ctx = Context(db=None, llm=None, chat=SimpleNamespace(id="discord:1"), client=SimpleNamespace(stage=lambda c: stages[0] if stages else None))

        async def call(name, **args):
            return (await run_tool(tools, ctx, name, args)).response
        assert "join_voice" in (await call("play_music", query="a"))["error"] and "error" in await call("control_music", action="stop")
        assert await jukebox.prompt(ctx) == ""
        stages.append(stage)
        assert (await call("play_music", query="a"))["status"] == "Playing now" and "before it: 1" in (await call("play_music", query="b", queue=True))["status"]
        assert "error" in await call("play_music", query="nothing")
        prompt = await jukebox.prompt(ctx)
        assert "Playing now: a" in prompt and "Volume: 40%." in prompt
        first = asyncio.create_task(call("play_music", query="slow"))
        await asyncio.sleep(0.02)
        assert (await call("play_music", query="c"))["volume_percent"] == 40  # "no, I meant c"
        assert "dropped" in (await first)["status"] and stage.songs[2:] == [("c", True)]
        await asyncio.gather(call("play_music", query="slow"), call("play_music", query="d", queue=True))
        assert stage.songs[3:] == [("slow", True), ("d", False)]  # in the order of the requests
        assert "waits" in (await call("control_music", action="listen"))["status"] and stage.done.pop() == ("listen",)
        for action in ("skip", "repeat_on", "status"):
            await call("control_music", action=action)
        assert "error" in await call("control_music", action="volume") and "error" in await call("control_music", action="dance")
        await call("control_music", action="volume", volume=70)
        await call("control_music", action="quieter")
        await call("control_music", action="louder")
        assert stage.done == [("skip",), ("repeat", True), ("volume", 70), ("volume", 55), ("volume", 70)]
        stage.vol = 10
        await call("control_music", action="quieter")
        assert stage.vol == 5
        await call("control_music", action="louder")
        assert stage.vol == 10
    asyncio.run(scenario())


def test_youtube_pick_best_entry_skips_reactions_and_news():
    from connectors.music.youtube import pick_best_entry
    entries = [
        {"id": "react1", "duration": 553, "uploader": "НЮБЕРГ LIVE", "title": "NYBERG listens to 3 Days of Rain"},
        {"id": "news1", "duration": 620, "uploader": "Новости дня", "title": "Три дня дождя: разбор и реакция"},
        {"id": "song1", "duration": 243, "uploader": "Три дня дождя", "title": "Три дня дождя — За край (Премьера клипа)"},
    ]
    picked = pick_best_entry(entries, "Три дня дождя Выходной")
    assert picked["id"] == "song1"


def test_jukebox_light_picker_uses_context_and_retries():
    from connectors.music.aloud import Jukebox, TrackPick

    class Stage:
        def __init__(self):
            self.songs = []
        def add(self, song, at_once):
            self.songs.append((song.title, song.performer, at_once))
            return 0
        def status(self):
            return {"playing": f"{self.songs[-1][1]} - {self.songs[-1][0]}" if self.songs else None, "volume_percent": 40}

    class FakePickerLLM:
        def __init__(self, answers):
            self.answers = list(answers)
            self.prompts = []
        async def ask_json(self, schema, prompt, role="main", **kw):
            self.prompts.append((role, prompt))
            return self.answers.pop(0)

    async def scenario():
        stage, jukebox = Stage(), Jukebox()
        searches, downloads = [], []
        async def fake_search(query, limit=5):
            searches.append(query)
            if "Дерево" in query:
                return [{"track_id": "yt_derevo", "title": "Кино — Дерево", "uploader": "Кино - Topic", "duration": "3:18"}]
            return [
                {"track_id": "yt_pod", "title": "NYBERG listens to 3 Days of Rain", "uploader": "НЮБЕРГ LIVE", "duration": "9:13"},
                {"track_id": "yt_song", "title": "Три дня дождя — За край", "uploader": "Три дня дождя", "duration": "4:03"},
            ]
        async def fake_download(track_id=None, query=None, as_mp3=True, **kw):
            downloads.append((track_id, query))
            return (f"/tmp/{track_id}.m4a", f"Title-{track_id}", "Artist")
        jukebox._service.search_music = fake_search
        jukebox._service.download_track = fake_download
        tools = {t.name: t for t in await jukebox.tools()}

        # 1. Light picker skips reaction/podcast (#1) and picks real track (#2)
        llm = FakePickerLLM([
            TrackPick(choice=2, reason="real track, skip reaction"),
            # 2. On "не то, про дерево", light picker rejects candidates (choice=0) and retries with better_query
            TrackPick(choice=0, better_query="Кино Дерево", reason="wrong song, user asked about tree"),
            TrackPick(choice=1, reason="exact match"),
        ])
        chat = SimpleNamespace(id="discord:1", history=[{"role": "user", "text": "[Олег]: 🎙 включи песню Цоя про дерево"}])
        ctx = Context(db=None, llm=llm, chat=chat, client=SimpleNamespace(stage=lambda c: stage))

        res1 = (await run_tool(tools, ctx, "play_music", {"query": "Три дня дождя Выходной"})).response
        assert downloads[-1] == ("yt_song", "Три дня дождя Выходной")
        assert llm.prompts[0][0] == "light" and "NYBERG" in llm.prompts[0][1]

        res2 = (await run_tool(tools, ctx, "play_music", {"query": "Кино Группа крови"})).response
        assert searches[-1] == "Кино Дерево"
        assert downloads[-1] == ("yt_derevo", "Кино Дерево")
        assert "Artist - Title-yt_song" in (await jukebox.prompt(ctx))
    asyncio.run(scenario())
