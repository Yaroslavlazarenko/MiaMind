import asyncio

from clients.console import ConsoleClient
from conftest import needs_mongo, say, with_mia


@needs_mongo
def test_the_same_core_talks_in_a_terminal():
    async def scenario(mia, _):
        shown = []
        client = ConsoleClient(mia, lines=["Привет\n", "\n"], show=shown.append)
        mia.add_client(client)
        await asyncio.wait_for(client.run(), 10)
        return shown, (await mia.db.get_chat_context("console:me")).history
    shown, history = with_mia(scenario, say("И тебе!"))
    assert shown[-1] == "Мия: И тебе!" and [m["role"] for m in history] == ["user", "model"]
