"""Work in sessions of their own: Mia goes on talking while something long is being done, and writes when it is ready.

There are two ways in. The model hands work over itself (`start_background_job`), or an answer takes longer than
PATIENCE_SECONDS and is moved here with everything it has found, so that the chat is free again. Jobs are kept in the
database and begin again after a restart.
"""
import asyncio
import logging
import uuid
from dataclasses import asdict
from datetime import datetime
from typing import Any, Optional

from core import clock
from core.client import Answer, NotAllowed, NotDelivered
from core.inbox import MAX_RESTARTS
from core.tools import Context, Person

logger = logging.getLogger(__name__)

PATIENCE_SECONDS = 60       # an answer that takes longer goes on in a session of its own
MAX_JOB_SECONDS = 60 * 60
MAX_JOBS_PER_CHAT = 3


class Jobs:
    def __init__(self, mia: Any):
        self._mia = mia
        self._saved = mia.db.db["jobs"]
        self._running: dict = {}  # job id -> (job, task)

    def in_chat(self, chat_id: Any) -> list:
        return [job for job, _ in self._running.values() if job["chat_id"] == chat_id]

    async def start(self, ctx: Context, title: str, request: str) -> Optional[str]:
        """Begin a job and return its id, or None if the chat has too many already."""
        if len(self.in_chat(ctx.chat.id)) >= MAX_JOBS_PER_CHAT:
            return None
        return (await self._save(ctx, title, request, self._work))["_id"]

    async def adopt(self, ctx: Context, title: str, request: str, answer: asyncio.Task) -> str:
        """Take over an answer that is being worked on already."""
        async def go_on(_: dict) -> Answer:
            return await answer  # cancelling the job cancels it too
        return (await self._save(ctx, title, request, go_on))["_id"]

    async def cancel(self, chat_id: Any, job_id: str) -> bool:
        job, task = self._running.get(job_id, (None, None))
        if not job or job["chat_id"] != chat_id:
            return False
        task.cancel()
        await self._saved.delete_one({"_id": job_id})
        return True

    async def resume(self) -> None:
        """Begin again what a restart interrupted."""
        for job in await self._saved.find().sort("at", 1).to_list(None):
            if not self._mia.client_for(job["chat_id"]):
                continue
            if job["restarts"] >= MAX_RESTARTS:
                logger.error(f"Giving up on job {job['_id']}: Mia stopped {MAX_RESTARTS} times without finishing it")
                await self._saved.delete_one({"_id": job["_id"]})
                continue
            await self._saved.update_one({"_id": job["_id"]}, {"$inc": {"restarts": 1}})
            self._launch(job, self._work)

    async def close(self) -> None:
        """Stop working. The jobs stay in the database."""
        tasks = [task for _, task in self._running.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --- the work ---

    async def _save(self, ctx: Context, title: str, request: str, work: Any) -> dict:
        job = {"_id": uuid.uuid4().hex[:8], "chat_id": ctx.chat.id, "chat_title": ctx.chat_title, "title": title[:120], "request": request,
               "sender": asdict(ctx.sender) if ctx.sender else None, "at": datetime.utcnow(), "restarts": 0}
        await self._saved.insert_one(job)
        self._launch(job, work)
        return job

    def _launch(self, job: dict, work: Any) -> None:
        self._running[job["_id"]] = (job, asyncio.create_task(self._run(job, work)))

    async def _run(self, job: dict, work: Any) -> None:
        chat_id = job["chat_id"]
        logger.info(f"Job {job['_id']} in chat {chat_id}: {job['title']}")
        try:
            try:
                answer = await asyncio.wait_for(work(job), MAX_JOB_SECONDS)
            except asyncio.TimeoutError:
                logger.error(f"Job {job['_id']} took too long and was given up")
                answer = Answer(failed=True)
            except Exception as e:
                logger.error(f"Job {job['_id']} failed: {e}", exc_info=True)
                answer = Answer(failed=True)
            if answer.failed:
                answer = Answer(f"Не получилось доделать: {job['title']}. Попробуем ещё раз?")
            if answer.text or answer.outbox:
                async with self._mia.lock(chat_id):
                    # Read now: the conversation has gone on in the meantime
                    chat = await self._mia.db.get_chat_context(chat_id)
                    await self._mia.send(self._mia.client_for(chat_id), chat, answer)
        except (NotAllowed, NotDelivered) as e:
            logger.error(f"The result of job {job['_id']} did not reach chat {chat_id}: {e}")
        except Exception as e:
            logger.error(f"Could not hand over job {job['_id']}: {e}", exc_info=True)
        finally:
            self._running.pop(job["_id"], None)
        # Not reached when Mia is stopped: then the job begins again after the start
        await self._saved.delete_one({"_id": job["_id"]})

    async def _context(self, job: dict) -> Context:
        chat = await self._mia.db.get_chat_context(job["chat_id"])
        return self._mia.context(
            chat, self._mia.client_for(job["chat_id"]), sender=Person(**job["sender"]) if job["sender"] else None,
            chat_title=job["chat_title"], timestamp=clock.stamp(clock.now()))

    async def _work(self, job: dict) -> Answer:
        return await self._mia.agent.answer(await self._context(job), (
            "[СИСТЕМА: Это фоновая задача, которую ты взяла раньше в этом чате. Собеседник знает, что ты ею занята, и продолжает общаться. "
            "Сделай её до конца прямо сейчас: времени достаточно, используй любые инструменты, в том числе медленные. "
            "Потом напиши готовый результат одним сообщением, в своём стиле, сразу с сути. Не обещай сделать позже.]\n"
            f"Задача: {job['title']}\n{job['request']}"), background=True)
