import json
from datetime import datetime, timedelta

import pytest

from conftest import needs_mongo, say, with_mia
from connectors.diary import DiaryPages
from core import clock, diary as diary_module
from core.diary import Diary
from core.tools import run_tool


def local(ago):
    return f"{clock.now() - timedelta(hours=ago):%Y-%m-%d %H:%M}"


def page(*entries):
    return say("Вот:\n" + "\n".join(f"{local(a)} | {local(b)} | {doing} | {happened}".strip() for a, b, doing, happened in entries))


def prompts(mia):
    return ["".join(r.messages[0].parts) for r in mia.llm.requests]


@needs_mongo
def test_her_life_goes_on():
    async def scenario(mia, client):
        diary = Diary(mia.db, mia.llm, mia.gatekeeper)
        chat = await mia.open_chat("fake:1", False)
        await mia.db.users.update_one({"telegram_id": "fake:1"}, {"$set": {"first_name": "Оля"}})
        connector, ctx = DiaryPages(diary), mia.context(chat, client, aloud=True)
        assert await connector.prompt(ctx) == ""
        assert await diary.write() == 4 and await diary.write() == 0  # three days in three pages, then nothing for some hours
        asked = prompts(mia)
        assert len(asked) == 3 and all("Оля" in a for a in asked)  # nobody from her chats gets into the stories
        assert "ёлку" not in asked[0] and "ёлку" in asked[1] and "мопса" in asked[2]
        text = await connector.prompt(ctx)
        assert text.index("Олег уронил ёлку") < text.index("ищу мопса") < text.index("дома")
        entries = await diary._entries()
        assert all(a["end"] <= b["start"] for a, b in zip(entries, entries[1:])) and (datetime.utcnow() - entries[-1]["end"]).total_seconds() < 120

        async def search(**args):
            return (await run_tool({t.name: t for t in await connector.tools()}, ctx, "search_diary", args)).response
        assert "ищу мопса" in (await search(query="мопс"))["diary"] and "ёлку" not in (await search(query="мопс"))["diary"]  # another case of the word
        assert "ёлку" in (await search(date=local(70)[:10]))["diary"]
        assert "Nothing" in (await search(query="кит"))["diary"] and "error" in await search(date="вчера") and "error" in await search()
    with_mia(scenario, page((72, 60, "в студии", "Олег уронил ёлку."), (59, 48, "сплю", "")), page((48, 24, "ищу мопса", "")),
             page((30, 0, "дома", "Чайка украла пробку.")))  # begins too early


@needs_mongo
def test_what_matters_of_the_old_days_stays(monkeypatch):
    monkeypatch.setattr(diary_module, "ENTRIES_TRIGGER", 3)
    monkeypatch.setattr(diary_module, "LIVE_ENTRIES", 1)
    monkeypatch.setattr(diary_module, "MAX_EPOCHS", 2)

    async def scenario(mia, client):
        diary = Diary(mia.db, mia.llm, mia.gatekeeper)
        begin = datetime.utcnow() - timedelta(days=30)

        async def days(n):
            for _ in range(n):
                count = await mia.db.diary.count_documents({"epoch": None})
                await mia.db.diary.insert_one({"start": begin + timedelta(days=count), "end": begin + timedelta(days=count, hours=1), "doing": f"дело{count}", "happened": "", "packed": False})
            await diary._compact()
        await days(3)
        assert "дело0" in await diary.read() and not mia.llm.requests
        await days(1)
        text = await diary.read()
        assert "главное1" in text and "дело2" not in text and text.index("главное1") < text.index("дело3")
        assert "дело1" in await diary.search("дело1")  # nothing is lost
        await days(3)
        await days(3)
        text = await diary.read()
        assert "главное1" not in text and text.index("слитое") < text.index("главное3") < text.index("дело9")
        assert len(await diary._entries()) == 10
    summary = [say(json.dumps({"topics": [], "participants": [], "summary": f"главное{i}"})) for i in (1, 2, 3)]
    with_mia(scenario, *summary, say("слитое"))


@needs_mongo
def test_a_useless_page_is_not_kept():
    async def scenario(mia, client):
        with pytest.raises(ValueError):
            await Diary(mia.db, mia.llm, mia.gatekeeper).write()
        assert not await mia.db.diary.count_documents({})
    with_mia(scenario, page((200, 190, "давно", "")))
