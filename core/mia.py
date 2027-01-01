"""Mia herself: collects messages from all clients, decides whether to answer, answers and remembers."""
import asyncio
import logging
import time
from typing import Any, Optional

from core import history, jobs
from core.accounts import Accounts
from core.agent import Agent
from core.client import Answer, Batch, ChatClient, Incoming, NotAllowed, NotDelivered
from core.database import ChatContext, DatabaseManager
from core.gatekeeper import Gatekeeper
from core.groups import Groups
from core.inbox import Inbox
from core.jobs import Jobs
from core.live import LiveModel
from core.llm import LLM
from core.tools import Context, Person, Toolbox

logger = logging.getLogger(__name__)

# People split a thought into several messages: wait this long after the last one before answering
QUIET_SECONDS = 3.0
FINISH_SECONDS = 4.0  # what is not ready by then is answered after the restart
MAX_ANSWER_SECONDS = 10 * 60  # long work goes to the background, this is for something that hangs
DETACHED = (
    "[СИСТЕМА: Ответ на последнее сообщение требует долгой работы. Он уже отделён в отдельную сессию и делается там, "
    "результат придёт отдельным сообщением, а ты свободна и можешь общаться дальше. Скажи об этом собеседнику одной короткой "
    "фразой в своём стиле. Не давай результат, не выдумывай его и не называй сроков.]")
DETACHED_TEXT = "Это надолго, занимаюсь отдельно и напишу, как будет готово. А пока можем болтать дальше)"


class Mia:
    def __init__(self, db: DatabaseManager, llm: LLM, toolbox: Toolbox, gatekeeper: Gatekeeper,
                 live: Optional[LiveModel] = None):
        self.db = db
        self.llm = llm
        self.toolbox = toolbox
        self.agent = Agent(llm, toolbox)
        self.gatekeeper = gatekeeper
        self.live = live  # for voice channels
        self.inbox = Inbox(db)
        self.jobs = Jobs(self)
        self.accounts = Accounts(self)
        self.groups = Groups(self)
        self.clients: dict = {}
        self._locks: dict = {}
        self._queues: dict = {}   # chat id -> messages that wait for an answer
        self._last_at: dict = {}  # chat id -> when the last message came
        self._workers: dict = {}  # chat id -> the task that answers in this chat
        self._taken: set = set()  # messages that wait or are being answered

    # --- clients and chats ---

    def add_client(self, client: ChatClient) -> None:
        self.clients[client.name] = client
        self.toolbox.connectors += client.everywhere

    def client_for(self, chat_id: Any) -> Optional[ChatClient]:
        name = chat_id.partition(":")[0] if isinstance(chat_id, str) else "telegram"
        return self.clients.get(name)

    def lock(self, chat_id: Any) -> asyncio.Lock:
        """Held while Mia thinks about a chat, so that two answers never overlap."""
        return self._locks.setdefault(chat_id, asyncio.Lock())

    async def open_chat(self, chat_id: Any, is_group: bool, title: str = "", person: Optional[Person] = None) -> ChatContext:
        """The chat as it is in the database now; created on the first message."""
        await self.groups.load()
        if is_group:
            doc = await self.db.get_or_create_group(telegram_chat_id=chat_id, name=title or "Unknown Group")
        else:
            doc = await self._user(chat_id, person)
        return ChatContext(self.db, chat_id, is_group, doc)

    async def _user(self, user_id: Any, person: Optional[Person]) -> dict:
        names = {"username": person.username, "first_name": person.first_name, "last_name": person.last_name} if person else {}
        return await self.db.get_or_create_user(telegram_id=user_id, **names)

    def context(self, chat: ChatContext, client: Optional[ChatClient], **details: Any) -> Context:
        return Context(chat=chat, db=self.db, llm=self.llm, client=client, jobs=self.jobs, accounts=self.accounts, groups=self.groups, **details)

    # --- incoming messages ---

    async def receive(self, client: ChatClient, chat_id: Any, is_group: bool, title: str, message: Incoming) -> None:
        """Take a message; the answer follows when the person has stopped writing."""
        key = Inbox.key(chat_id, message.message_id)
        if key in self._taken:
            return
        self._taken.add(key)
        if not message.again:
            await self.inbox.put(client.name, chat_id, is_group, title, message)
        self._last_at[chat_id] = time.monotonic()
        self._queues.setdefault(chat_id, []).append(message)
        self._start_worker(client, chat_id, is_group, title)

    async def resume(self) -> None:
        """Answer the messages that a restart left without an answer."""
        await self.groups.load()  # reminders and voice channels do not open a chat first
        found = await self.inbox.unfinished(list(self.clients))
        if found:
            logger.info(f"Continuing with {len(found)} message(s) from before the restart")
        for name, chat_id, is_group, title, message in found:
            await self.receive(self.clients[name], chat_id, is_group, title, message)
        await self.jobs.resume()

    def _start_worker(self, client: ChatClient, chat_id: Any, is_group: bool, title: str) -> None:
        worker = self._workers.get(chat_id)
        if worker is None or worker.done():
            self._workers[chat_id] = asyncio.create_task(self._work(client, chat_id, is_group, title))

    async def _work(self, client: ChatClient, chat_id: Any, is_group: bool, title: str) -> None:
        while self._queues.get(chat_id):
            wait = self._last_at.get(chat_id, 0.0) + QUIET_SECONDS - time.monotonic()
            if wait > 0.01:
                await asyncio.sleep(wait)
                continue
            items = self._queues.pop(chat_id)
            try:
                chat = await self.open_chat(chat_id, is_group, title, items[-1].sender)
                await asyncio.wait_for(self._handle(client, chat, title, items), MAX_ANSWER_SECONDS)
            except asyncio.TimeoutError:
                logger.critical(f"The answer in chat {chat_id} took too long and was given up")
            except (NotAllowed, NotDelivered) as e:
                logger.error(f"The answer did not reach chat {chat_id}: {e}")
            except Exception as e:
                logger.critical(f"Could not handle messages in chat {chat_id}: {e}", exc_info=True)
            # Not reached when Mia is stopped: then the messages stay in the inbox
            await self.inbox.done(chat_id, items)
            self._taken.difference_update(Inbox.key(chat_id, i.message_id) for i in items)

    async def _handle(self, client: ChatClient, chat: ChatContext, title: str, items: list) -> None:
        last = items[-1]
        batch = Batch(items, text=_joined(items), media=[i.media for i in items if i.media])
        try:
            await self.db.mark_chat_activity(chat.id, chat.is_group)
        except Exception as e:
            logger.error(f"Could not note the activity in chat {chat.id}: {e}")

        async with self.lock(chat.id):
            if chat.is_group:
                if not await client.can_send(chat.id):
                    logger.info(f"Not allowed to write to chat {chat.id}, only remembering")
                    return await self._remember(chat, items)
                has_code = await self.groups.has_open_code(chat.id, batch.text)
                if not has_code and not await self.gatekeeper.wants_answer(self.context(chat, client), batch.text):
                    return await self._remember(chat, items)

            async with client.typing(chat.id):
                ctx = self.context(chat, client, sender=last.sender, message_id=last.message_id, timestamp=last.timestamp,
                                   chat_title=title if chat.is_group else "Private Chat")
                await self.toolbox.enrich(ctx, batch)
                await self._user(last.sender.id, last.sender)
                ctx.profile = await client.profile(ctx)
                # Saved before the answer, so that nothing is lost if Mia is restarted meanwhile
                await self._remember(chat, items, pending=True)
                answer = await self._answer_or_detach(ctx, batch)
                for item in items:
                    chat.confirm_message(item.message_id)
                if answer is None:
                    answer = Answer(await self.agent.say(ctx, DETACHED, DETACHED_TEXT))

            await self.send(client, chat, answer, reply_to=last.message_id if chat.is_group else None, answered=items)
            await history.compact(chat, self.gatekeeper)

    async def _answer_or_detach(self, ctx: Context, batch: Batch) -> Optional[Answer]:
        """The answer, or None if it takes long and goes on in a session of its own."""
        photos = [i.photo_id for i in batch.items if i.photo_id]
        ctx.job = jobs.JobProgress()
        working = asyncio.create_task(self.agent.answer(ctx, batch.text, batch.media, photos))
        try:
            done, _ = await asyncio.wait([working], timeout=jobs.PATIENCE_SECONDS)
        except asyncio.CancelledError:
            working.cancel()
            raise
        if done:
            return working.result()
        logger.info(f"The answer in chat {ctx.chat.id} takes long and goes on in the background")
        asked = "\n".join(i.text for i in batch.items if i.text)
        await self.jobs.adopt(ctx, asked.replace("\n", " ")[:120] or "ответ на сообщение", asked, working)
        return None

    async def _remember(self, chat: ChatContext, items: list, pending: bool = False) -> None:
        for item in items:
            known = item.again and next(
                (m for m in chat.history if m.get("message_id") == item.message_id and m.get("role") == "user"), None)
            if known:
                if pending:
                    known["pending"] = True  # only in memory, the database never has this mark
            elif item.db_text:
                await chat.add_message(
                    "user", item.db_text, item.message_id, timestamp=item.timestamp, pending=pending,
                    media_type="photo" if item.photo_id else None, file_id=item.photo_id)

    # --- outgoing messages ---

    async def send(self, client: ChatClient, chat: ChatContext, answer: Answer, reply_to: Optional[int] = None,
                   answered: Optional[list] = None) -> int:
        """Send an answer and write every sent message to the history. Returns how many there were."""
        count = 0
        async for sent in client.deliver(chat, answer, reply_to):
            count += 1
            if count == 1 and answered:  # half an answer is better than the same answer twice
                await self.inbox.done(chat.id, answered)
            try:
                await chat.add_message(
                    "model", sent.text, sent.message_id, timestamp=sent.timestamp,
                    media_type="photo" if sent.photo_id else None, file_id=sent.photo_id)
            except Exception as e:  # it is already in the chat: sending it again would be worse
                logger.error(f"Message {sent.message_id} in chat {chat.id} is not in the history: {e}")
        return count

    async def wait(self, chat_id: Any) -> None:
        """Until everything that was received in a chat is answered."""
        if worker := self._workers.get(chat_id):
            await asyncio.wait([worker])

    async def close(self) -> None:
        """Give answers that are almost ready a few seconds, then stop."""
        busy = [w for w in self._workers.values() if not w.done()]
        if busy:
            _, late = await asyncio.wait(busy, timeout=FINISH_SECONDS)
            for worker in late:
                worker.cancel()
            await asyncio.gather(*late, return_exceptions=True)
        await self.jobs.close()
        await self.toolbox.close()


def _joined(items: list) -> str:
    if len(items) == 1:
        return items[0].text
    return "\n".join(
        f"[MsgID: {i.message_id}] " + (f"[{i.timestamp}] " if i.timestamp else "") + i.text for i in items if i.text)
