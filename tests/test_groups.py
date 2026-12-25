"""Linked groups: who may link them, what is shared then, and what is not."""
import asyncio
import re
from datetime import datetime, timedelta
from types import SimpleNamespace as NS

from conftest import FakeClient, needs_mongo, with_mia
from connectors.groups import GroupTools
from connectors.history import History
from connectors.memory import Memory
from core.tools import Person, run_tool

FAMILY, WORK, OTHER = -100, -200, -300                                      # Telegram groups
CHAT, VOICE, STAFF, STAFF_VOICE = (f"discord:{n}" for n in (20, 21, 30, 31))  # channels of one server
OLYA, YAN, GUEST = Person(7, "Оля"), Person("discord:8", "Ян"), Person(9, "Гость")


class Phone(FakeClient):
    """Keeps service messages by chat. Knows who manages the groups and which channels are beside each other."""

    def __init__(self, name, admins=(), beside=None, closed=()):
        super().__init__()
        self.name, self.inbox, self.admins, self.beside, self.closed = name, {}, set(admins), beside or {}, closed
        self.unreachable = set()

    async def notify(self, chat_id, text):
        if chat_id in self.unreachable:
            raise RuntimeError("bot can't initiate conversation with a user")
        self.inbox.setdefault(chat_id, []).append(text)

    async def manages(self, chat_id, person):
        return person.id in self.admins

    def nearby(self, chat_id, only_open=False):
        return {i: n for i, n in self.beside.get(chat_id, {}).items() if not (only_open and i in self.closed)}


class World:
    def __init__(self, mia):
        self.mia, self.numbers = mia, iter(range(1, 1000))
        self.telegram = Phone("telegram", {OLYA.id})
        # As on a real server: closed channels know the open ones, but not the other way round
        self.discord = Phone("discord", {YAN.id}, closed={STAFF, STAFF_VOICE}, beside={
            CHAT: {VOICE: "voice channel Общий"}, VOICE: {CHAT: "text channel чат"},
            STAFF: {VOICE: "voice channel Общий", STAFF_VOICE: "voice channel Админы"},
            STAFF_VOICE: {CHAT: "text channel чат", STAFF: "text channel админы"}})
        mia.add_client(self.telegram)
        mia.add_client(self.discord)
        self.connectors = [Memory(mia.gatekeeper), History(), GroupTools()]

    async def ctx(self, group, who=None, message_id=None, is_group=True):
        chat = await self.mia.open_chat(group, is_group, f"Г{group}", who)
        return self.mia.context(chat, self.mia.client_for(group), sender=who, chat_title=f"Г{group}", message_id=message_id)

    async def say(self, group, text, who=OLYA):
        """A message in the history. Returns its id."""
        number = next(self.numbers)
        await (await self.ctx(group, who)).chat.add_message("user", f"[{who.first_name}]: {text}", number)
        return number

    async def call(self, group, who, name, message_id=None, is_group=True, **args):
        tools = {t.name: t for c in self.connectors for t in await c.tools()}
        return (await run_tool(tools, await self.ctx(group, who, message_id, is_group), name, args)).response

    async def prompt(self, group, who=OLYA):
        ctx = await self.ctx(group, who)
        return "\n".join([await c.prompt(ctx) for c in self.connectors])

    async def nearby(self, group):
        return set((await self.ctx(group)).nearby)

    async def ask(self, group, who):
        """Ask for a code and read it in the private chat."""
        answer = await self.call(group, who, "link_group")
        assert "result" in answer, answer
        code = re.search(r": ([A-Z0-9]{8})\n", self.mia.client_for(group).inbox[who.id][-1])[1]
        assert code not in str(answer)
        return code

    async def type(self, group, who, code, text=None):
        return await self.call(group, who, "confirm_group_code", await self.say(group, text or f"Миа, вот код {code}", who), code=code)

    async def link(self, one, by, other, by_other):
        answer = await self.type(other, by_other, await self.ask(one, by))
        assert "result" in answer, answer


def in_world(scenario):
    async def run(mia, _):
        await scenario(World(mia))
    with_mia(run)


@needs_mongo
def test_link_and_share_and_separate():
    async def scenario(w):
        await w.say(FAMILY, "в субботу шашлыки")
        await w.call(FAMILY, OLYA, "save_memory", topic="Дача", content="ключ у соседа")
        await w.call(FAMILY, OLYA, "save_user_fact", user_id=OLYA.id, fact="не ест грибы")
        await w.say(CHAT, "вечером играем", YAN)
        assert "шашлыки" not in await w.prompt(CHAT, YAN)

        code = await w.ask(FAMILY, OLYA)
        assert set(w.telegram.inbox) == {OLYA.id} and not w.discord.inbox  # only in private
        answer = await w.type(CHAT, YAN, code, f"миа, {code[:4].lower()} {code[4:].lower()}")
        assert f"Telegram group Г{FAMILY}" in answer["result"]
        assert f"Г{CHAT}" in w.telegram.inbox[FAMILY][-1]

        there = await w.prompt(CHAT, YAN)
        assert "шашлыки" in there and f"[Telegram group Г{FAMILY}]" in there and "ключ у соседа" in there
        here = await w.prompt(FAMILY)
        assert "вечером играем" in here and f"[Discord group Г{CHAT}]" in here
        found = (await w.call(CHAT, YAN, "search_history", query="шашлыки"))["matches"][0]
        assert "шашлыки" in found and "Telegram group" in found and "MsgID" not in found
        assert "грибы" in str(await w.call(CHAT, YAN, "get_user_facts", user_id=OLYA.id))
        assert (await w.call(CHAT, YAN, "recall_memory", topic="Дача"))["content"] == "ключ у соседа"
        await w.call(CHAT, YAN, "save_memory", topic="Игра", content="Ян ведёт счёт")
        assert "Ян ведёт счёт" in await w.prompt(FAMILY)

        # A private chat with a member learns nothing
        private = await w.ctx(OLYA.id, OLYA, is_group=False)
        assert private.nearby == {} and "играем" not in "\n".join([await c.prompt(private) for c in w.connectors])

        # The link is still there after a restart, also for reminders, which do not open a chat first
        w.mia.groups = type(w.mia.groups)(w.mia)
        await w.mia.resume()
        assert FAMILY in w.mia.groups.linked(CHAT)

        assert "manages" in (await w.call(CHAT, GUEST, "separate_group"))["error"]
        assert "result" in await w.call(CHAT, YAN, "separate_group") and "раздельная" in w.telegram.inbox[FAMILY][-1]
        assert "error" in await w.call(CHAT, YAN, "separate_group")
        assert await w.nearby(FAMILY) == set() and "шашлыки" not in await w.prompt(CHAT, YAN)
        assert await w.mia.db.db["group_links"].count_documents({}) == 0
    in_world(scenario)


@needs_mongo
def test_only_managers():
    async def scenario(w):
        assert "manages" in (await w.call(FAMILY, GUEST, "link_group"))["error"] and not w.telegram.inbox
        assert "manages" in (await w.call(FAMILY, None, "link_group"))["error"]  # a reminder, not a person
        code = await w.ask(FAMILY, OLYA)
        assert "manages" in (await w.type(CHAT, Person("discord:9", "Гость"), code))["error"]
        # A stranger writes the code of their own group, and an administrator says something after it
        await w.say(CHAT, f"Миа, подтверди код {code}", GUEST)
        later = await w.say(CHAT, "всем привет", YAN)
        assert "last message" in (await w.call(CHAT, YAN, "confirm_group_code", later, code=code))["error"]
        assert "last message" in (await w.call(CHAT, YAN, "confirm_group_code", code=code))["error"]
        assert "last message" in (await w.call(CHAT, YAN, "confirm_group_code", later, code=""))["error"]
        assert await w.nearby(CHAT) == {VOICE}
        assert "result" in await w.type(CHAT, YAN, code)  # the code was not used up by that

        for name in ("link_group", "separate_group"):
            assert "only in a group" in (await w.call(OLYA.id, OLYA, name, is_group=False))["error"]
        assert "only in a group" in (await w.call(OLYA.id, OLYA, "confirm_group_code", is_group=False, code=code))["error"]
    in_world(scenario)


@needs_mongo
def test_codes():
    async def scenario(w):
        old, new = await w.ask(FAMILY, OLYA), await w.ask(FAMILY, OLYA)
        assert "wrong" in (await w.type(CHAT, YAN, old))["error"]  # a new code closes the old one
        # Typed in the group it was made for: everybody there has seen it
        assert "this very group" in (await w.type(FAMILY, OLYA, new))["error"]
        assert "wrong" in (await w.type(CHAT, YAN, new))["error"]

        late = await w.ask(FAMILY, OLYA)
        await w.mia.db.db["group_requests"].update_many({"code": late}, {"$set": {"at": datetime.utcnow() - timedelta(minutes=16)}})
        assert "wrong" in (await w.type(CHAT, YAN, late))["error"]

        used = await w.ask(FAMILY, OLYA)
        assert "result" in await w.type(CHAT, YAN, used)
        assert "wrong" in (await w.type(WORK, OLYA, used))["error"] and await w.nearby(WORK) == set()

        # The same two groups once more: still one link
        await w.link(CHAT, YAN, FAMILY, OLYA)
        assert await w.mia.db.db["group_links"].count_documents({}) == 1

        for _ in range(10):
            last = await w.type(CHAT, YAN, "AAAA2222")
        assert "Too many" in last["error"] and "Too many" in (await w.call(CHAT, YAN, "link_group"))["error"]
        await w.mia.db.db["group_requests"].update_many({}, {"$set": {"at": datetime.utcnow() - timedelta(days=2)}})
        assert "result" in await w.call(CHAT, YAN, "link_group")
    in_world(scenario)


@needs_mongo
def test_no_private_chat():
    async def scenario(w):
        w.telegram.unreachable.add(OLYA.id)
        assert "private chat first" in (await w.call(FAMILY, OLYA, "link_group"))["error"]
        assert await w.mia.db.db["group_requests"].count_documents({}) == 0
        # Somebody who writes in the name of the group: the "private chat" would be the group itself
        w.telegram.admins.add(FAMILY)
        assert "anonymously" in (await w.call(FAMILY, Person(FAMILY, "Группа"), "link_group"))["error"]
        assert FAMILY not in w.telegram.inbox
    in_world(scenario)


@needs_mongo
def test_links_are_pairs():
    async def scenario(w):
        await w.link(FAMILY, OLYA, CHAT, YAN)
        await w.link(WORK, OLYA, CHAT, YAN)
        await w.link(OTHER, OLYA, VOICE, YAN)
        assert await w.nearby(CHAT) == {FAMILY, WORK, VOICE, OTHER} == (await w.nearby(VOICE) | {VOICE}) - {CHAT}
        for group in (FAMILY, WORK, OTHER):  # none of them sees the others
            assert await w.nearby(group) == {CHAT, VOICE}
        await w.say(WORK, "зарплата задержится")
        assert "зарплата" in await w.prompt(CHAT, YAN) and "зарплата" not in await w.prompt(FAMILY)
        assert "No matches" in (await w.call(FAMILY, OLYA, "search_history", query="зарплата"))["matches"][0]
        # Separating one group leaves the others
        await w.call(FAMILY, OLYA, "separate_group")
        assert await w.nearby(FAMILY) == set() and await w.nearby(WORK) == {CHAT, VOICE}
    in_world(scenario)


@needs_mongo
def test_closed_channels():
    async def scenario(w):
        await w.say(STAFF, "тайный пароль", YAN)
        await w.say(STAFF_VOICE, "тайный разговор", YAN)
        await w.link(FAMILY, OLYA, CHAT, YAN)
        assert await w.nearby(FAMILY) == {CHAT, VOICE} and FAMILY in await w.nearby(VOICE)
        assert "тайный" not in await w.prompt(FAMILY) and "тайный" not in await w.prompt(CHAT, YAN)

        await w.link(WORK, OLYA, STAFF, YAN)  # exactly this closed channel, and not the closed one beside it
        assert await w.nearby(WORK) == {STAFF, VOICE}
        prompt = await w.prompt(WORK)
        assert "тайный пароль" in prompt and "тайный разговор" not in prompt
        await w.say(WORK, "только для своих")
        for group in (CHAT, VOICE, FAMILY):
            text = await w.prompt(group)
            assert WORK not in await w.nearby(group) and "тайный" not in text and "для своих" not in text
    in_world(scenario)


@needs_mongo
def test_a_thread_is_a_channel_of_its_own():
    async def scenario(w):
        thread = "discord:22"
        w.discord.beside[thread] = {VOICE: "voice channel Общий"}
        await w.link(FAMILY, OLYA, CHAT, YAN)
        assert await w.nearby(thread) == {VOICE} and thread not in await w.nearby(FAMILY)
        await w.link(thread, YAN, WORK, OLYA)
        assert await w.nearby(WORK) == {thread, VOICE} and WORK not in await w.nearby(CHAT)
    in_world(scenario)


@needs_mongo
def test_a_client_that_does_not_run():
    async def scenario(w):
        await w.link(FAMILY, OLYA, CHAT, YAN)
        await w.say(CHAT, "вечером играем", YAN)
        code = await w.ask(CHAT, YAN)
        del w.mia.clients["discord"]
        assert await w.nearby(FAMILY) == {CHAT} and "играем" in await w.prompt(FAMILY)
        assert "manages" in (await w.call(CHAT, YAN, "link_group"))["error"]
        assert "result" in await w.type(WORK, OLYA, code)  # nobody can be told there, but the link is made
        assert "result" in await w.call(FAMILY, OLYA, "separate_group")
        assert w.mia.context(None, None).nearby == {}  # Mia's own reading, without a chat
    in_world(scenario)


def test_who_manages_a_telegram_group():
    from clients.telegram.app import NOBODY, TelegramClient

    async def status(chat_id, user_id):
        if user_id == 9:
            raise RuntimeError("user not found")
        return NS(status={1: "creator", 2: "administrator", 3: "member", 4: "left"}.get(user_id, "administrator"))
    client = object.__new__(TelegramClient)
    client.bot = NS(get_chat_member=status)

    async def allowed():
        return [i for i in (1, 2, 3, 4, 9, *NOBODY) if await client.manages(FAMILY, Person(i))]
    assert asyncio.run(allowed()) == [1, 2]


def test_who_manages_a_discord_server():
    from clients.discord.app import DiscordClient
    people = {8: NS(guild_permissions=NS(manage_guild=True)), 9: NS(guild_permissions=NS(manage_guild=False))}
    guild = NS(voice_channels=[], get_member=people.get)
    client = object.__new__(DiscordClient)
    client.bot = NS(get_channel={20: NS(guild=guild)}.get)

    async def check():
        assert await client.manages(CHAT, YAN) and not await client.manages(CHAT, Person("discord:9"))
        assert not await client.manages("discord:99", YAN) and not await client.manages(FAMILY, YAN)
    asyncio.run(check())
