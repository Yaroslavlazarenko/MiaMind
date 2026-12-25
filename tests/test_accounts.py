"""One person with several accounts: who may link them, and what is shared then."""
import re
from datetime import datetime, timedelta

from conftest import FakeClient, needs_mongo, with_mia
from connectors.accounts import AccountTools
from connectors.history import History
from connectors.memory import Memory
from core.proactive import Proactive
from core.tools import Person, run_tool

TELEGRAM, DISCORD, STRANGER = 7, "discord:8", "discord:9"


class Phone(FakeClient):
    """Keeps service messages by chat."""

    def __init__(self, name):
        super().__init__()
        self.name, self.inbox = name, {}

    async def notify(self, chat_id, text):
        self.inbox.setdefault(chat_id, []).append(text)


class World:
    def __init__(self, mia):
        self.mia, self.telegram, self.discord = mia, Phone("telegram"), Phone("discord")
        mia.add_client(self.telegram)
        mia.add_client(self.discord)
        self.connectors = [Memory(mia.gatekeeper), History(), AccountTools()]

    async def ctx(self, who, group=None):
        person = {TELEGRAM: Person(TELEGRAM, "Оля", username="Olya_tg"), DISCORD: Person(DISCORD, "olya", username="olya.d"),
                  STRANGER: Person(STRANGER, "x", username="stranger")}[who]
        await self.mia.open_chat(who, False, person=person)
        chat = await self.mia.open_chat(group or who, bool(group), "Группа", person)
        return self.mia.context(chat, self.mia.client_for(who), sender=person, chat_title="чат")

    async def call(self, who, name, group=None, **args):
        tools = {t.name: t for c in self.connectors for t in await c.tools()}
        return (await run_tool(tools, await self.ctx(who, group), name, args)).response

    async def prompt(self, who, group=None):
        ctx = await self.ctx(who, group)
        return "\n".join([await c.prompt(ctx) for c in self.connectors])

    def code(self, client, who):
        return re.search(r"\b\d{6}\b", client.inbox[who][-1])[0]


def in_world(scenario):
    async def run(mia, _):
        world = World(mia)
        await world.ctx(TELEGRAM)
        await world.ctx(DISCORD)
        await scenario(world)
    with_mia(run)


@needs_mongo
def test_link_and_share_and_separate():
    async def scenario(w):
        await w.call(TELEGRAM, "save_user_fact", user_id=7, fact="боится грозы")
        await w.call(TELEGRAM, "save_memory", topic="Кот", content="Рыжий Борис")
        await (await w.ctx(TELEGRAM)).chat.add_message("user", "завтра собеседование", 1)
        assert "грозы" not in await w.prompt(DISCORD)

        assert "result" in await w.call(DISCORD, "link_account", nickname="@olya_TG", where="Telegram")
        code = w.code(w.telegram, TELEGRAM)
        assert "olya.d" in w.telegram.inbox[TELEGRAM][0] and "error" in await w.call(TELEGRAM, "confirm_account_code", code=code)
        assert "wrong" in (await w.call(DISCORD, "confirm_account_code", code="12"))["error"]
        assert "result" in await w.call(DISCORD, "confirm_account_code", code=f"вот: {code}")
        assert "общая" in w.telegram.inbox[TELEGRAM][-1] and "error" in await w.call(DISCORD, "confirm_account_code", code=code)

        prompt = await w.prompt(DISCORD)
        assert "боится грозы" in prompt and "Борис" in prompt and "завтра собеседование" in prompt and "Telegram (Olya_tg)" in prompt
        assert "собеседование" in (await w.call(DISCORD, "search_history", query="собеседование"))["matches"][0]
        assert "MsgID" not in (await w.call(DISCORD, "search_history", query="собеседование"))["matches"][0]
        await w.call(DISCORD, "save_memory", topic="Кот", content="Борис похудел")
        assert (await w.call(TELEGRAM, "recall_memory", topic="Кот"))["content"] == "Борис похудел"
        await w.call(DISCORD, "save_user_fact", user_id=DISCORD, fact="любит чай")
        assert "любит чай" in await w.prompt(TELEGRAM)
        await w.call(DISCORD, "delete_user_fact", user_id=DISCORD, fact="боится грозы")
        assert "грозы" not in await w.prompt(TELEGRAM)

        # Only in private: a group learns nothing, not even through the tools
        for text in (await w.prompt(DISCORD, "discord:100"), str(await w.call(DISCORD, "get_user_facts", "discord:100", user_id=TELEGRAM)),
                     str(await w.call(STRANGER, "get_user_facts", user_id=TELEGRAM)), await w.prompt(STRANGER)):
            assert "чай" not in text and "Борис" not in text and "собеседование" not in text and "Olya_tg" not in text

        assert "result" in await w.call(TELEGRAM, "separate_account") and "error" in await w.call(TELEGRAM, "separate_account")
        assert "любит чай" not in await w.prompt(TELEGRAM) and "любит чай" in await w.prompt(DISCORD)
    in_world(scenario)


@needs_mongo
def test_strangers_learn_nothing():
    async def scenario(w):
        unknown = await w.call(STRANGER, "link_account", nickname="nobody", where="telegram")
        known = await w.call(STRANGER, "link_account", nickname="olya_tg", where="telegram")
        assert unknown == known  # does not tell who talks with Mia
        code = w.code(w.telegram, TELEGRAM)
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            assert "wrong" in (await w.call(STRANGER, "confirm_account_code", code=wrong))["error"]
        assert "no valid code" in (await w.call(STRANGER, "confirm_account_code", code=code))["error"]
        assert "error" in await w.call(STRANGER, "link_account", "discord:100", nickname="olya_tg", where="telegram")  # in a group
        for _ in range(3):
            await w.call(STRANGER, "link_account", nickname="olya_tg", where="telegram")
        assert "Too many" in (await w.call(STRANGER, "link_account", nickname="olya_tg", where="telegram"))["error"]
        assert len(w.telegram.inbox[TELEGRAM]) == 4
        # The code is old, or belongs to somebody else
        code = w.code(w.telegram, TELEGRAM)
        assert "error" in await w.call(DISCORD, "confirm_account_code", code=code)
        await w.mia.db.db["link_requests"].update_many({}, {"$set": {"at": datetime.utcnow() - timedelta(minutes=16)}})
        assert "error" in await w.call(STRANGER, "confirm_account_code", code=code)
        assert await w.mia.db.accounts_of(TELEGRAM) == [TELEGRAM]
    in_world(scenario)


@needs_mongo
def test_one_first_message_for_one_person():
    async def scenario(w):
        users = w.mia.db.users
        for account, hours in ((TELEGRAM, 30), (DISCORD, 20)):
            await users.update_one({"telegram_id": account}, {"$set": {
                "history": [{"role": "user", "text": "а"}], "proactive.last_user_message_at": datetime.utcnow() - timedelta(hours=hours)}})
        proactive = Proactive(w.mia, None)

        async def chosen():
            return {c["telegram_id"] for c in await proactive._get_eligible_chats(False, {"messaging_probability": 1.1})}
        assert await chosen() == {TELEGRAM, DISCORD}
        await w.mia.db.link_accounts(TELEGRAM, DISCORD)
        assert await chosen() == {DISCORD}
    in_world(scenario)


@needs_mongo
def test_three_accounts():
    async def scenario(w):
        db = w.mia.db
        await db.link_accounts(1, 2)
        await db.link_accounts(3, "discord:4")
        await db.link_accounts(2, 3)
        assert set(await db.accounts_of("discord:4")) == {1, 2, 3, "discord:4"} and await db.links.count_documents({}) == 1
        await db.separate_account(3)
        assert await db.accounts_of(3) == [3] and set(await db.accounts_of(1)) == {1, 2, "discord:4"}
    in_world(scenario)
