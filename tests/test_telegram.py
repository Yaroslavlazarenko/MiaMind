import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import Message

from clients.telegram import delivery, incoming
from clients.telegram.formatting import reaction, split_html
from conftest import FakeLLM, needs_mongo, with_mia
from core.client import Answer, NotAllowed, NotDelivered
from core.tools import Audio, ClientAction, Image, Voice

BOT_ID = 99


def refused(text):
    return TelegramBadRequest(method=None, message=f"Bad Request: {text}")


class FakeBot:
    """Remembers what is sent; `errors` maps a method to the errors of its next calls."""
    id = BOT_ID

    def __init__(self, **errors):
        self.calls, self.errors = [], errors

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            self.calls.append((name, args, kwargs))
            if self.errors.get(name) and (error := self.errors[name].pop(0)):
                raise error
            return NS(message_id=len(self.calls), date=datetime(2026, 1, 1, tzinfo=timezone.utc),
                      photo=[NS(file_id="P" * 30)] if name == "send_photo" else None)
        return call

    def sent(self, name):
        return [k for n, _, k in self.calls if n == name]


@pytest.fixture(autouse=True)
def no_pause(monkeypatch):
    monkeypatch.setattr(delivery, "PAUSE", 0)


def deliver(answer, bot=None, reply_to=None, thread=None):
    bot, edits = bot or FakeBot(), []

    async def edit(*args):
        edits.append(args)

    async def collect():
        return [s async for s in delivery.Delivery(bot, NS(id=-5, edit_bot_message=edit), thread).run(answer, reply_to)]
    return asyncio.run(collect()), bot, edits


def test_text_in_parts_with_a_reply_in_a_topic():
    sent, bot, _ = deliver(Answer("<b>раз\n\nдва</b>"), reply_to=3, thread=8)
    first, second = bot.sent("send_message")
    assert first["reply_parameters"].message_id == 3 and second["reply_parameters"] is None
    assert first["message_thread_id"] == second["message_thread_id"] == 8
    assert [s.text for s in sent] == ["<b>раз</b>", "<b>два</b>"]


def test_quote_that_is_not_found_and_broken_html():
    bot = FakeBot(send_message=[refused("quote not found"), None])
    deliver(Answer("да", [ClientAction("reply", {"message_id": 4, "quote": "нет такого"})]), bot)
    assert [m["reply_parameters"].quote for m in bot.sent("send_message")] == ["нет такого", None]
    bot = FakeBot(send_message=[refused("can't parse entities"), None])
    deliver(Answer("a < b"), bot)
    assert bot.sent("send_message")[1]["text"] in ("a < b", "a &lt; b")
    bot = FakeBot(send_message=[refused("x"), refused("x"), None])
    sent, _, _ = deliver(Answer("1 < 2"), bot, reply_to=1)
    assert len(sent) == 1


def test_trouble():
    with pytest.raises(NotAllowed):
        deliver(Answer("да"), FakeBot(send_message=[TelegramForbiddenError(method=None, message="Forbidden: bot was blocked by the user")]))
    with pytest.raises(NotDelivered):
        deliver(Answer("да"), FakeBot(send_message=[OSError("no network")]))
    sent, _, _ = deliver(Answer("раз\n\nдва\n\nтри"), FakeBot(send_message=[None, OSError("no network"), None]))
    assert [s.text for s in sent] == ["раз", "три"]


def test_picture_has_one_comment():
    sent, bot, _ = deliver(Answer("Держи кота", [Image(b"x", "кот", "")]))
    assert bot.sent("send_photo")[0]["caption"] == "Держи кота" and not bot.sent("send_message")
    assert sent[0].photo_id and "кот\nCaption: Держи кота" in sent[0].text
    assert delivery.merge_caption("Кот", "кот") == ("Кот", "") and delivery.merge_caption("Кот", "Вот кот!") == ("Вот кот!", "")
    assert delivery.merge_caption("А", "Б") == ("А\n\nБ", "") and delivery.merge_caption("А", "Б" * 1024) == ("А", "Б" * 1024)


def test_voice_replaces_text_and_music_keeps_it():
    sent, bot, _ = deliver(Answer("Привет!", [Voice(b"x", "Привет")]))
    assert [s.text for s in sent] == ["🎤 [Голосовое]: Привет"] and not bot.sent("send_message")
    sent, bot, _ = deliver(Answer("Ссылки: https://t.me/a/1", [Voice(b"x", "Привет")]))
    assert [s.text for s in sent] == ["🎤 [Голосовое]: Привет", "Ссылки: https://t.me/a/1"]
    assert bot.sent("send_message")[0]["text"] == "Ссылки: https://t.me/a/1"
    sent, bot, _ = deliver(Answer("Лови", [Audio("Песня", "Кто-то", url="http://x")]))
    assert [s.text for s in sent] == ["🎵 [Музыка]: Кто-то - Песня", "Лови"]
    _, bot, _ = deliver(Answer("Лови", [Audio("Песня", "Мия", url="http://x", generated=True)]))
    assert bot.sent("send_audio")[0]["caption"] == "Лови" and not bot.sent("send_message")


def test_actions():
    sent, bot, edits = deliver(Answer("", [
        ClientAction("reaction", {"emoji": "❤️", "message_ids": [1, 2]}), ClientAction("reaction", {"emoji": "🦖", "message_ids": [1]}),
        ClientAction("edit", {"message_id": 5, "text": "новый"}), ClientAction("sticker", {"file_id": "s", "about": "кот"})]))
    assert [c[1][:2] for c in bot.calls if c[0] == "set_message_reaction"] == [(-5, 1), (-5, 2)]
    assert edits == [(5, "новый")] and [s.text for s in sent] == ["*(Отправила стикер: кот)*"]


def test_formatting():
    assert reaction("❤️") == "❤" and reaction("👨‍💻") and not reaction("🦖") and not reaction(None)
    assert split_html("a<br>b<p>c</p>\n\n\n\nd") == ["a\nbc", "d"]
    long = split_html("слово " * 2000)
    assert len(long) > 2 and all(len(p) <= 4096 for p in long) and sum(p.count("слово") for p in long) == 2000


# --- incoming ---

def message(**fields):
    chat = fields.pop("chat", {"id": 7, "type": "private"})
    sender = {"id": 7, "is_bot": False, "first_name": "Оля", "language_code": "ru"}
    return Message.model_validate({"message_id": 1, "date": 1767261600, "chat": chat, "from": sender, **fields})


GROUP = {"id": -5, "type": "supergroup", "title": "Группа"}
FILE = {"file_id": "F", "file_unique_id": "U"}


def receive(monkeypatch, m, handler="on_media", data=b"data", speech="слышу", twice=False):
    """What the core gets for a Telegram message."""
    got = []

    async def chat(*_):
        return NS(is_disabled=False, responds_to=lambda kind: True)

    async def load(*_):
        return data

    async def transcribe(_):
        return speech

    async def describe(_):
        return "рыжий кот"
    for name in ("download", "image", "sound_of_video"):
        monkeypatch.setattr(incoming.media, name, load)
    client = NS(bot=NS(id=BOT_ID), handle="@mia_bot", stickers=NS(describe=describe), remember_thread=lambda *a: got.append(a))

    async def take(*args):
        got.append(args[-1])
    mia = NS(open_chat=chat, llm=FakeLLM(), receive=take)
    receiver = incoming.Receiver(client, mia, NS(is_configured=True, transcribe_audio=transcribe))

    async def run():
        for _ in range(1 + twice):
            await getattr(receiver, handler)(m)
    asyncio.run(run())
    return got


def test_text(monkeypatch):
    got, = receive(monkeypatch, message(text="Привет"), "on_text", twice=True)
    assert got.text == got.db_text == "Привет" and got.sender.id == 7 and got.timestamp == "2026-01-01 12:00"
    reply = {"message_id": 2, "date": 1, "chat": GROUP, "from": {"id": BOT_ID, "is_bot": True, "first_name": "M"}, "text": "Как дела?"}
    thread, got = receive(monkeypatch, message(text="Норм", chat=GROUP, reply_to_message=reply, is_topic_message=True, message_thread_id=8), "on_text")
    assert got.text == '*[В ответ на Mia: "Как дела?"]*\n[Оля]: Норм' and got.reply_text == "Как дела?" and thread == (-5, 1, 8)


def test_media(monkeypatch):
    photo = [{**FILE, "width": 1, "height": 1, "file_size": 10}]
    got, = receive(monkeypatch, message(photo=photo, caption="смотри"))
    assert got.photo_id == "F" and got.media.mime == "image/jpeg" and got.text == "смотри" and "FileID: F)*\nCaption/Audio: смотри" in got.db_text
    got, = receive(monkeypatch, message(voice={**FILE, "duration": 1, "file_size": 10}))
    assert got.text == got.db_text == "🎤 [Голосовое]: слышу" and got.media is None
    got, = receive(monkeypatch, message(document={**FILE, "file_name": "a.pdf", "mime_type": "application/pdf"}))
    assert got.text == "📄 [PDF: a.pdf]" and got.media.mime == "application/pdf" and got.photo_id is None
    got, = receive(monkeypatch, message(document={**FILE, "file_name": "a.zip"}))
    assert "неподдерживаемый" in got.text and got.media is None
    note = {**FILE, "length": 1, "duration": 1, "file_size": 10}
    got, = receive(monkeypatch, message(video_note=note))
    assert got.media.mime == "video/mp4" and "Visuals: Привет!" in got.db_text and "слышу" in got.text
    sticker = {**FILE, "type": "regular", "width": 1, "height": 1, "is_animated": False, "is_video": False}
    got, = receive(monkeypatch, message(sticker=sticker))
    assert "рыжий кот" in got.text == got.db_text or "рыжий кот" in got.db_text


def test_video_with_caption_and_speech(monkeypatch):
    video = {**FILE, "width": 1, "height": 1, "duration": 1, "file_size": 10}
    got, = receive(monkeypatch, message(video=video, caption="глянь"))
    assert "глянь" in got.text and "слышу" in got.text and got.media.mime == "video/mp4"


def test_files_that_cannot_be_read(monkeypatch):
    big = {**FILE, "width": 1, "height": 1, "duration": 1, "file_size": 10 ** 8}
    got, = receive(monkeypatch, message(video=big), data=None)
    assert "over the 4.5MB limit" in got.text and "too large" in got.db_text
    assert receive(monkeypatch, message(video=big, chat=GROUP), data=None) == []
    assert len(receive(monkeypatch, message(video=big, chat=GROUP, caption="Мия, глянь"), data=None)) == 1
    small = [{**FILE, "width": 1, "height": 1, "file_size": 10}]
    got, = receive(monkeypatch, message(photo=small), data=None)
    assert "failed" in got.text


@needs_mongo
def test_updates_reach_the_core():
    """The whole client with real aiogram routing; only the network is missing."""
    from aiogram.types import Update

    from clients.telegram import TelegramClient
    from core.config import Config
    got, seen = [], []

    async def note(name, *args):
        seen.append((name, *args))

    async def chat(*_):
        return NS(is_disabled=False, responds_to=lambda kind: True, update_message_reactions=lambda *a: note("reaction", *a),
                  update_user_message_text=lambda *a: note("edit", *a))

    async def receive(*args):
        got.append(args)

    async def run(real, _):
        mia = NS(db=real.db, llm=FakeLLM(), open_chat=chat, receive=receive)
        client = TelegramClient(Config(_env_file=None, bot_token="1:x"), mia, NS(is_configured=False))
        base = {"date": 1767261600, "chat": {**GROUP}, "from": {"id": 7, "is_bot": False, "first_name": "Оля"}}
        for number, update in enumerate([
                {"message": {**base, "message_id": 1, "text": "Мия?"}}, {"message": {**base, "message_id": 2, "text": "/unknown"}},
                {"edited_message": {**base, "message_id": 1, "text": "Мия!", "edit_date": 1767261660}},
                {"message_reaction": {"chat": GROUP, "message_id": 1, "date": 1, "user": base["from"], "old_reaction": [],
                                      "new_reaction": [{"type": "emoji", "emoji": "🔥"}]}}]):
            await client._dispatcher.feed_update(client.bot, Update.model_validate({"update_id": number, **update}))
        assert set(client._dispatcher.resolve_used_update_types()) == {"message", "edited_message", "message_reaction"}
        await client.stop()
        await client.close()
        assert await real.db.db["telegram_updates"].count_documents({}) == 0
    with_mia(run)
    assert [(a[1], a[2], a[4].text) for a in got] == [(-5, True, "[Оля]: Мия?")]
    assert seen == [("edit", 1, "[Оля]: Мия!", "2026-01-01 12:01"), ("reaction", 1, ["🔥"])]


@needs_mongo
def test_message_interrupted_while_it_is_read():
    from aiogram import Bot, Dispatcher
    from aiogram.types import Update

    from clients.telegram.updates import Updates

    async def run(mia, _):
        store, bot, read, stuck = mia.db.db["telegram_updates"], Bot("1:x"), [], asyncio.Event()

        def dispatcher(handler):
            updates, made = Updates(mia.db), Dispatcher()
            made.update.outer_middleware(updates)
            made.message.register(handler)
            return updates, made

        async def slow(m):
            stuck.set()
            await asyncio.sleep(60)

        async def quick(m):
            read.append((m.text, m.message_id, m.bot is bot))
        update = Update.model_validate({"update_id": 5, "message": {
            "message_id": 1, "date": 1767261600, "chat": GROUP, "text": "http://x.y", "link_preview_options": {"url": "http://x.y"},
            "from": {"id": 7, "is_bot": False, "first_name": "Оля"}}}, context={"bot": bot})
        task = asyncio.create_task(dispatcher(slow)[1].feed_update(bot, update))
        await stuck.wait()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert await store.count_documents({}) == 1
        updates, again = dispatcher(quick)
        await updates.read_again(again, bot)
        assert read == [("http://x.y", 1, True)] and await store.count_documents({}) == 0
        await store.insert_one({"_id": 6, "update": update.model_dump_json(exclude_unset=True), "restarts": 3})
        await updates.read_again(again, bot)
        assert len(read) == 1 and await store.count_documents({}) == 0
    with_mia(run)
