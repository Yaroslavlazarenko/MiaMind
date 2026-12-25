import json
from datetime import datetime, timedelta

from conftest import FakeClient, needs_mongo, say, with_mia
from core.proactive import Proactive
from core.tools import Connector, tool
from core.world_memory import WorldMemory


class Web(Connector):
    name = "web"

    @tool(web=True)
    async def web_search(self, ctx, query: str) -> dict:
        """Search."""
        return {"result": f"Про {query}: https://example.com/a " + "текст " * 40}


@needs_mongo
def test_research_is_remembered():
    async def scenario(mia, client):
        memory = WorldMemory(mia.db, mia.gatekeeper)
        done = await Proactive(mia, memory).do_research_cycle()
        return done, await memory.get_recent_topics(5), mia.llm.requests
    result = say(json.dumps({"topic_label": "Маяки", "digest": "Маяки строят давно. " * 10, "source_urls": ["https://example.com/a"]}))
    done, topics, requests = with_mia(scenario, say("", ("web_search", {"query": "маяки"})), result, connectors=[Web()])
    assert done and topics == ["Маяки"] and [t.name for t in requests[0].tools] == ["web_search"]


def first_message(decision, client=None):
    async def scenario(mia, client):
        chat = await mia.open_chat("fake:1", False)
        await chat.add_message("user", "пока", 1)
        await mia.db.users.update_one({"telegram_id": "fake:1"}, {"$set": {"proactive": {
            "last_user_message_at": datetime.utcnow() - timedelta(days=2), "consecutive_ignored": 0}}})
        await mia.db.update_system_settings({"proactive": {"messaging_probability": 1.0}})
        count = await Proactive(mia, WorldMemory(mia.db, mia.gatekeeper)).do_messaging_cycle()
        return count, client.sent, (await mia.db.get_chat_context("fake:1")).doc["proactive"]
    return with_mia(scenario, say(json.dumps(decision)), client=client)


@needs_mongo
def test_first_message():
    count, sent, state = first_message({"should_message": True, "message": "Слушай, а как кот?", "reasoning": "скучно"})
    assert count == 1 and sent == ["Слушай, а как кот?"] and state["awaiting_reply"] and state["last_proactive_message_id"] == 1001
    count, sent, state = first_message({"should_message": False, "reasoning": "не о чем"})
    assert count == 0 and not sent and "awaiting_reply" not in state


@needs_mongo
def test_blocked_chat_is_not_asked_again():
    write = {"should_message": True, "message": "Привет", "reasoning": "a"}
    count, sent, state = first_message(write, FakeClient(allowed="changed"))
    assert count == 0 and state["disabled"]
