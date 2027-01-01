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
    assert len({t.name for t in tools}) == len(tools) == 37 and all(len(t.spec.description) > 40 for t in tools)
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


def test_jukebox_hybrid_picker_parallel_search_and_retries():
    from connectors.music.aloud import Jukebox, MAX_PICK_ATTEMPTS, PICK_TIMEOUT_SECONDS, TrackPick

    assert MAX_PICK_ATTEMPTS == 2
    assert PICK_TIMEOUT_SECONDS <= 15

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
            searches.append((query, limit))
            if query.endswith("official audio"):
                if "Дерево" in query:
                    return [{"track_id": "yt_derevo", "title": "Кино — Дерево", "uploader": "Кино - Topic", "duration": "3:18"}]
                return [
                    {"track_id": "yt_pod", "title": "NYBERG listens to 3 Days of Rain", "uploader": "НЮБЕРГ LIVE", "duration": "9:13"},
                    {"track_id": "yt_official", "title": "Три дня дождя — За край (Official Audio)", "uploader": "Три дня дождя", "duration": "4:03"},
                ]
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

        # 1. Parallel search merges & deduplicates; LIGHT picker accepts high-confidence match including official audio
        llm = FakePickerLLM([
            TrackPick(choice=3, confidence="high", reason="official studio audio"),
            # 2. On "не то, про дерево", LIGHT returns choice=0 -> retries once with MAIN
            TrackPick(choice=0, better_query="Кино Дерево", confidence="high", reason="wrong song, user asked about tree"),
            TrackPick(choice=1, confidence="high", reason="exact match"),
            # 3. Exhausting MAX_PICK_ATTEMPTS=2 with choice=0 does NOT blindly download YouTube #1
            TrackPick(choice=0, better_query="Маша и Медведь Песенка про пчел", confidence="high", reason="only parody"),
            TrackPick(choice=0, better_query="Маша и Медведь Кто пчёлок уважает оригинал", confidence="high", reason="still no original"),
            # 4. Low confidence on LIGHT escalates to MAIN on the same attempt
            TrackPick(choice=1, confidence="low", reason="unsure"),
            TrackPick(choice=2, confidence="high", reason="confirmed by main"),
        ])
        chat = SimpleNamespace(id="discord:1", history=[{"role": "user", "text": "[Олег]: 🎙 включи песню Цоя про дерево"}])
        ctx = Context(db=None, llm=llm, chat=chat, client=SimpleNamespace(stage=lambda c: stage))

        (await run_tool(tools, ctx, "play_music", {"query": "Три дня дождя Выходной"})).response
        assert searches[:2] == [
            ("Три дня дождя Выходной", 8),
            ("Три дня дождя Выходной official audio", 6),
        ]
        # yt_pod is deduplicated, yt_song stays #2, yt_official is appended as #3
        assert downloads[-1] == ("yt_official", "Три дня дождя Выходной")
        assert llm.prompts[0][0] == "light" and "NYBERG" in llm.prompts[0][1]
        assert llm.prompts[0][1].count("[yt_pod]") == 1

        (await run_tool(tools, ctx, "play_music", {"query": "Кино Группа крови"})).response
        assert searches[-2:] == [("Кино Дерево", 8), ("Кино Дерево official audio", 6)]
        assert llm.prompts[-1][0] == "main"
        assert "Already tried queries: Кино Группа крови, Кино Дерево" in llm.prompts[-1][1]
        assert downloads[-1] == ("yt_derevo", "Кино Дерево")
        assert "Artist - Title-yt_official" in (await jukebox.prompt(ctx))

        searches_before = len(searches)
        downloads_before = len(downloads)
        res3 = (await run_tool(tools, ctx, "play_music", {"query": "Маша и Медведь Кто пчёлок уважает"})).response
        assert "error" in res3 and "still no original" in res3["error"]
        assert len(downloads) == downloads_before
        # Exactly 2 attempts (4 search calls: base + official audio each)
        assert [q for q, _ in searches[searches_before:]] == [
            "Маша и Медведь Кто пчёлок уважает",
            "Маша и Медведь Кто пчёлок уважает official audio",
            "Маша и Медведь Песенка про пчел",
            "Маша и Медведь Песенка про пчел official audio",
        ]

        # Low confidence from LIGHT triggers MAIN escalation without extra search
        searches_before = len(searches)
        prompts_before = len(llm.prompts)
        (await run_tool(tools, ctx, "play_music", {"query": "Три дня дождя За край"})).response
        assert len(searches) == searches_before + 2
        assert [r for r, _ in llm.prompts[prompts_before:]] == ["light", "main"]
        assert downloads[-1] == ("yt_song", "Три дня дождя За край")
    asyncio.run(scenario())


def test_jukebox_blocks_repeats_and_diversifies_unrequested_cliches():
    from connectors.music.aloud import Jukebox, TrackPick, TrackSuggestion

    class Stage:
        def __init__(self):
            self.songs = []
        def add(self, song, at_once):
            self.songs.append((song.performer, song.title))
            return 0
        def status(self):
            return {"playing": f"{self.songs[-1][0]} - {self.songs[-1][1]}" if self.songs else None, "volume_percent": 30}

    class FakeDiversifyLLM:
        def __init__(self):
            self.calls = []
        async def ask_json(self, schema, prompt, role="main", **kw):
            self.calls.append((schema.__name__, role, prompt))
            if schema is TrackSuggestion:
                return TrackSuggestion(suggestions=["Земфира - Искала", "Кино - Спокойная ночь", "Сплин - Выхода нет"])
            return TrackPick(choice=1, confidence="high", reason="matched fresh song")

    class FakeMusicDB:
        def __init__(self):
            self.rows = [
                {"track_id": "yt_djo1", "performer": "Djo", "title": "End Of Beginning", "query": "Djo End of Beginning"}
            ]
        async def get_recent_music(self, chat_id, limit=20):
            return list(self.rows[-limit:])
        async def record_played_music(self, chat_id, track_id, title, performer="", query="", max_entries=30):
            self.rows.append({"track_id": track_id, "performer": performer, "title": title, "query": query})

    async def scenario():
        stage, jukebox, db = Stage(), Jukebox(), FakeMusicDB()
        searches, downloads = [], []

        async def fake_search(query, limit=5):
            searches.append(query)
            if "Djo" in query:
                return [
                    {"track_id": "yt_djo1", "title": "Djo - End Of Beginning (Official Audio)", "uploader": "Djo", "duration": "2:39"},
                    {"track_id": "yt_djo2", "title": "Djo - End of Beginning (Official Visualiser)", "uploader": "Djo", "duration": "2:39"},
                ]
            return [{"track_id": "yt_fresh1", "title": f"{query} (Official Audio)", "uploader": "Fresh", "duration": "3:30"}]

        async def fake_download(track_id=None, query=None, as_mp3=True, **kw):
            downloads.append((track_id, query))
            if track_id == "yt_djo1":
                return ("/tmp/yt_djo1.m4a", "End Of Beginning", "Djo")
            return (f"/tmp/{track_id}.m4a", query.split(" - ", 1)[-1], query.split(" - ", 1)[0])

        jukebox._service.search_music = fake_search
        jukebox._service.download_track = fake_download
        tools = {t.name: t for t in await jukebox.tools()}
        llm = FakeDiversifyLLM()

        # 1. Hydrates DB history on prompt() so restarts do not forget previous tracks
        chat = SimpleNamespace(id="discord:1", history=[{"role": "user", "text": "[Олег]: 🎙 включи какую-нибудь русскую песню"}])
        ctx = Context(db=db, llm=llm, chat=chat, client=SimpleNamespace(stage=lambda c: stage))
        prompt = await jukebox.prompt(ctx)
        assert "Djo - End Of Beginning" in prompt

        # 2. Unrequested cliché query ("Miyagi Эндшпиль Minor") is automatically diversified BEFORE YouTube search
        res = (await run_tool(tools, ctx, "play_music", {"query": "Miyagi Эндшпиль Minor"})).response
        assert res["status"] == "Playing now"
        assert all("Miyagi" not in q for q in searches)
        assert downloads[-1][0] == "yt_fresh1"
        assert len(db.rows) == 2

        # 3. Attempting to replay already-played "Djo End Of Beginning" without user asking for it is diversified too
        searches_before = len(searches)
        res2 = (await run_tool(tools, ctx, "play_music", {"query": "Djo End Of Beginning"})).response
        assert res2["status"] == "Playing now"
        assert all("Djo" not in q for q in searches[searches_before:])

        # 4. Explicit request by user ("включи Joe is OSD") IS allowed (not blocked by anti-cliché)
        chat.history = [{"role": "user", "text": "[Олег]: 🎙 включи ещё раз Joe is OSD"}]
        searches_before = len(searches)
        res3 = (await run_tool(tools, ctx, "play_music", {"query": "Djo End Of Beginning"})).response
        assert res3["status"] == "Playing now"
        assert any("Djo End Of Beginning" in q for q in searches[searches_before:])

        # 5. Song mentioned 4+ user turns ago with STT spelling is still recognized as user-named (not swapped for random track)
        db.rows.append({"track_id": "yt_vyzee", "performer": "FLYME", "title": "Sophie, AI Voice - VYZEE", "query": "VYZEE"})
        jukebox._loaded_db.discard("discord:1")
        chat.history = [
            {"role": "user", "text": "[Олег]: 🎙 там название Vizi, Sofia AI Voice"},
            {"role": "user", "text": "[Олег]: 🎙 так и запишу"},
            {"role": "user", "text": "[Олег]: 🎙 а она всегда так?"},
            {"role": "user", "text": "[Олег]: 🎙 Мия"},
        ]
        searches_before = len(searches)
        res4 = (await run_tool(tools, ctx, "play_music", {"query": "FLYME - Sophie, AI Voice - VYZEE"})).response
        assert res4["status"] == "Playing now"
        assert any("VYZEE" in q for q in searches[searches_before:])

        # 6. Referring to a previously requested track ("эту песню, которую я попросил") is NOT hijacked
        chat.history = [{"role": "user", "text": "[Олег]: 🎙 включи вот эту песню, которую я попросил тебя"}]
        searches_before = len(searches)
        res4b = (await run_tool(tools, ctx, "play_music", {"query": "FLYME - Sophie, AI Voice - VYZEE"})).response
        assert res4b["status"] == "Playing now"
        assert any("VYZEE" in q for q in searches[searches_before:])

        # 7. Picker timeout (returns None / TimeoutError) falls back to top YouTube candidate instead of failing
        async def timeout_ask_json(schema, prompt, role="main", **kw):
            raise asyncio.TimeoutError()
        llm.ask_json = timeout_ask_json
        chat.history = [{"role": "user", "text": "[Олег]: 🎙 включи Слот Династия"}]
        res5 = (await run_tool(tools, ctx, "play_music", {"query": "Слот Династия"})).response
        assert res5["status"] == "Playing now"

    asyncio.run(scenario())


@needs_mongo
def test_jukebox_persists_and_uses_channel_music_taste():
    from connectors.music.aloud import Jukebox, MUSIC_TASTE_TOPIC, TasteUpdate, TrackPick, TrackSuggestion
    from connectors.memory import Memory

    class Stage:
        def __init__(self):
            self.playing = None
            self.songs = []
        def add(self, song, at_once):
            self.songs.append((song.performer, song.title))
            self.playing = f"{song.performer} - {song.title}"
            return 0
        def stop(self):
            self.playing = None
            return True
        def status(self):
            return {"playing": self.playing, "volume_percent": 30}

    class FakeTasteLLM:
        def __init__(self):
            self.calls = []
        async def ask_json(self, schema, prompt, role="main", **kw):
            self.calls.append((schema.__name__, prompt))
            if schema is TasteUpdate:
                if "Stopped" in prompt or "не слушаем" in prompt:
                    return TasteUpdate(
                        should_update=True,
                        notes="Нравится: русский рок, пост-панк | Не заходит: кальян-рэп | Вайб: живой и бодрый",
                    )
                return TasteUpdate(
                    should_update=True,
                    notes="Нравится: русский рок, пост-панк | Вайб: атмосферный",
                )
            if schema is TrackSuggestion:
                return TrackSuggestion(suggestions=["Би-2 - Полковнику никто не пишет"])
            return TrackPick(choice=1, confidence="high", reason="ok")

    async def scenario(mia, client):
        await mia.db.auto_memory.delete_many({})
        await mia.db.music_history.delete_many({})
        stage, jukebox = Stage(), Jukebox()

        async def fake_search(query, limit=5):
            return [{"track_id": "yt_1", "title": query, "uploader": "Band", "duration": "3:20"}]
        async def fake_download(track_id=None, query=None, as_mp3=True, **kw):
            return (f"/tmp/{track_id}.m4a", query, "Band")
        jukebox._service.search_music = fake_search
        jukebox._service.download_track = fake_download
        tools = {t.name: t for t in await jukebox.tools()}

        chat = await mia.open_chat("fake:voice1", True, "Сервер / Основной")
        chat.history = [{"role": "user", "text": "[Олег]: 🎙 включи что-то в стиле русского рока и пост-панка, нам такое заходит"}]
        llm = FakeTasteLLM()
        ctx = Context(db=mia.db, llm=llm, chat=chat, client=SimpleNamespace(stage=lambda c: stage))

        # 1. play_music schedules taste update and saves to auto_memory
        res = (await run_tool(tools, ctx, "play_music", {"query": "Агата Кристи Опиум"})).response
        assert res["status"] == "Playing now"
        await asyncio.gather(*list(jukebox._taste_tasks), return_exceptions=True)

        saved = await mia.db.recall_auto_memory("fake:voice1", MUSIC_TASTE_TOPIC)
        assert saved and "русский рок" in saved["content"]

        # 2. stopping a track after negative feedback updates the dislike in channel taste notes
        chat.history.append({"role": "user", "text": "[Олег]: 🎙 выключи это, кальян-рэп мы вообще не слушаем"})
        res_stop = (await run_tool(tools, ctx, "control_music", {"action": "stop"})).response
        assert res_stop["playing"] is None
        await asyncio.gather(*list(jukebox._taste_tasks), return_exceptions=True)

        saved2 = await mia.db.recall_auto_memory("fake:voice1", MUSIC_TASTE_TOPIC)
        assert saved2 and "кальян-рэп" in saved2["content"]

        # 3. Fresh Jukebox (simulating restart) + linked text chat via Memory.prompt both read persisted taste notes
        fresh = Jukebox()
        fresh_ctx = Context(db=mia.db, llm=llm, chat=chat, client=SimpleNamespace(stage=lambda c: stage))
        jprompt = await fresh.prompt(fresh_ctx)
        assert "Channel music taste notes (remembered):" in jprompt and "кальян-рэп" in jprompt

        text_chat = await mia.open_chat("fake:text1", True, "Сервер / Текст")
        nearby_client = SimpleNamespace(
            stage=lambda c: stage,
            nearby=lambda cid: {"fake:voice1": "Сервер / Основной"} if cid == "fake:text1" else {},
        )
        mem_ctx = Context(db=mia.db, llm=llm, chat=text_chat, client=nearby_client)
        mprompt = await Memory(mia.gatekeeper).prompt(mem_ctx)
        assert MUSIC_TASTE_TOPIC in mprompt and "русский рок" in mprompt

        # 4. _diversify_query receives the persisted channel taste notes
        chat.history = [{"role": "user", "text": "[Олег]: 🎙 поставь что-нибудь годное"}]
        fresh._service.search_music = fake_search
        fresh._service.download_track = fake_download
        fresh_tools = {t.name: t for t in await fresh.tools()}
        await run_tool(fresh_tools, fresh_ctx, "play_music", {"query": "какая-нибудь музыка"})
        suggest_prompts = [p for name, p in llm.calls if name == "TrackSuggestion"]
        assert suggest_prompts and "кальян-рэп" in suggest_prompts[-1]

    with_mia(scenario)


