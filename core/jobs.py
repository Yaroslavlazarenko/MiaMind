"""Work in sessions of their own: Mia goes on talking while something long is being done, and writes when it is ready.

There are two ways in. The model hands work over itself (`start_background_job`), or an answer takes longer than
PATIENCE_SECONDS and is moved here with everything it has found, so that the chat is free again. Jobs are kept in the
database and begin again after a restart.
"""
import asyncio
import logging
import sys
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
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


@dataclass
class JobProgress:
    """Live execution state and clarification channel shared between Jobs and Agent."""
    started_monotonic: float = field(default_factory=time.monotonic)
    turn: int = 0
    max_turns: int = 20
    stage: str = "starting"           # starting | thinking | running_tools | summarizing | finishing | cancelling
    current_tool: Optional[str] = None
    recent_tools: list[str] = field(default_factory=list)
    tools_count: int = 0
    updates: list[dict] = field(default_factory=list)
    _pending: list[str] = field(default_factory=list)
    accepting_updates: bool = True

    def set_turn(self, turn: int, max_turns: int, stage: str = "thinking") -> None:
        self.turn = turn
        self.max_turns = max_turns
        self.stage = stage
        self.current_tool = None

    def set_stage(self, stage: str) -> None:
        self.stage = stage
        if stage != "running_tools":
            self.current_tool = None

    def start_tool(self, name: str) -> None:
        self.stage = "running_tools"
        self.current_tool = name
        self.tools_count += 1
        self.recent_tools.append(name)
        if len(self.recent_tools) > 10:
            self.recent_tools = self.recent_tools[-10:]

    def finish_tool(self) -> None:
        self.current_tool = None

    def add_update(self, text: str, at: datetime) -> None:
        self.updates.append({"text": text, "at": at})
        self._pending.append(text)

    def drain_updates(self) -> list[str]:
        if not self._pending:
            return []
        items = list(self._pending)
        self._pending.clear()
        return items

    def close_updates(self) -> None:
        self.accepting_updates = False

    def finish(self) -> None:
        self.accepting_updates = False
        self.current_tool = None
        if self.stage != "cancelling":
            self.stage = "finishing"


@dataclass
class ActiveJob:
    job: dict
    task: asyncio.Task
    progress: JobProgress
    adopted: bool = False
    status: str = "running"  # running | cancelling


class Jobs:
    def __init__(self, mia: Any):
        self._mia = mia
        self._saved = mia.db.db["jobs"]
        self._running: dict[str, ActiveJob] = {}

    def in_chat(self, chat_id: Any) -> list:
        return [entry.job for entry in self._running.values()
                if entry.job["chat_id"] == chat_id and entry.status != "cancelling"]

    def statuses(self, chat_id: Any) -> list[dict]:
        return [self._format_status(entry) for entry in self._running.values() if entry.job["chat_id"] == chat_id]

    def status(self, chat_id: Any, job_id: str) -> Optional[dict]:
        entry = self._running.get(job_id)
        if not entry or entry.job["chat_id"] != chat_id:
            return None
        return self._format_status(entry)

    async def start(self, ctx: Context, title: str, request: str) -> Optional[str]:
        """Begin a job and return its id, or None if the chat has too many already."""
        if len(self.in_chat(ctx.chat.id)) >= MAX_JOBS_PER_CHAT:
            return None
        return (await self._save(ctx, title, request, self._work))["_id"]

    async def adopt(self, ctx: Context, title: str, request: str, answer: asyncio.Task) -> str:
        """Take over an answer that is being worked on already."""
        progress = ctx.job if isinstance(ctx.job, JobProgress) else JobProgress()
        ctx.job = progress

        async def go_on(_: dict) -> Answer:
            return await answer  # cancelling the job cancels it too

        return (await self._save(ctx, title, request, go_on, progress=progress, adopted=True))["_id"]

    async def update(self, chat_id: Any, job_id: str, instruction: str) -> dict:
        """Pass a clarification or extra instruction to a running job in this chat."""
        entry = self._running.get(job_id)
        if not entry or entry.job["chat_id"] != chat_id:
            return {"error": f"No active background job '{job_id}' in this chat (it may have already finished or been cancelled)."}
        if entry.status == "cancelling" or entry.progress.stage == "cancelling":
            return {"error": f"Background job '{job_id}' is already being cancelled and cannot accept updates."}
        if not entry.progress.accepting_updates:
            return {"error": f"Background job '{job_id}' is already on its final step and cannot incorporate new instructions. Start a new job if needed."}
        now = datetime.utcnow()
        note = {"text": instruction, "at": now}
        entry.progress.add_update(instruction, now)
        entry.job.setdefault("updates", []).append(note)
        await self._saved.update_one({"_id": job_id}, {"$push": {"updates": note}})
        logger.info(f"Updated job {job_id} in chat {chat_id}: {instruction[:120]}")
        return {
            "result": "Clarification delivered to the running background job.",
            "job_id": job_id,
            "updates_count": len(entry.progress.updates),
        }

    async def cancel(self, chat_id: Any, job_id: str) -> bool:
        entry = self._running.get(job_id)
        if not entry or entry.job["chat_id"] != chat_id or entry.status == "cancelling":
            return False
        entry.status = "cancelling"
        entry.progress.stage = "cancelling"
        entry.progress.accepting_updates = False
        entry.progress.current_tool = None
        entry.task.cancel()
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
        tasks = [entry.task for entry in self._running.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # --- the work ---

    async def _save(self, ctx: Context, title: str, request: str, work: Any,
                    progress: Optional[JobProgress] = None, adopted: bool = False) -> dict:
        job = {
            "_id": uuid.uuid4().hex[:8],
            "chat_id": ctx.chat.id,
            "chat_title": ctx.chat_title,
            "title": title[:120],
            "request": request,
            "updates": [],
            "sender": asdict(ctx.sender) if ctx.sender else None,
            "at": datetime.utcnow(),
            "restarts": 0,
        }
        await self._saved.insert_one(job)
        self._launch(job, work, progress=progress, adopted=adopted)
        return job

    def _launch(self, job: dict, work: Any, progress: Optional[JobProgress] = None, adopted: bool = False) -> None:
        if progress is None:
            history_updates = [
                {"text": u["text"] if isinstance(u, dict) else str(u), "at": u.get("at") if isinstance(u, dict) else None}
                for u in (job.get("updates") or [])
            ]
            progress = JobProgress(updates=history_updates)
        task = asyncio.create_task(self._run(job, work))
        self._running[job["_id"]] = ActiveJob(job=job, task=task, progress=progress, adopted=adopted)

    @asynccontextmanager
    async def _typing(self, chat_id: Any):
        """Show typing in chat while a background job works, without letting typing errors fail the job."""
        client = self._mia.client_for(chat_id)
        if not client:
            yield
            return
        cm = client.typing(chat_id)
        entered = False
        try:
            await cm.__aenter__()
            entered = True
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"Could not start typing in {chat_id}: {e!r}")
        exc = (None, None, None)
        try:
            yield
        except BaseException:
            exc = sys.exc_info()
            raise
        finally:
            if entered:
                try:
                    await cm.__aexit__(*exc)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.debug(f"Could not stop typing in {chat_id}: {e!r}")

    async def _run(self, job: dict, work: Any) -> None:
        chat_id = job["chat_id"]
        logger.info(f"Job {job['_id']} in chat {chat_id}: {job['title']}")
        try:
            try:
                async with self._typing(chat_id):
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
        entry = self._running.get(job["_id"])
        updates_snapshot = list(job.get("updates") or [])
        ctx = await self._context(job)
        if entry:
            ctx.job = entry.progress
        updates_text = ""
        if updates_snapshot:
            lines = "\n".join(f"- {u['text'] if isinstance(u, dict) else u}" for u in updates_snapshot)
            updates_text = f"\n\nДополнительные уточнения от собеседника:\n{lines}"
        return await self._mia.agent.answer(ctx, (
            "[СИСТЕМА: Это фоновая задача, которую ты взяла раньше в этом чате. Собеседник знает, что ты ею занята, и продолжает общаться. "
            "Сделай её до конца прямо сейчас: времени достаточно, используй любые инструменты, в том числе медленные. "
            "Потом напиши готовый результат одним сообщением, в своём стиле, сразу с сути. Не обещай сделать позже.]\n"
            f"Задача: {job['title']}\n{job['request']}{updates_text}"), background=True)

    @staticmethod
    def _format_status(entry: ActiveJob) -> dict:
        job = entry.job
        p = entry.progress
        elapsed = round(max(0.0, time.monotonic() - p.started_monotonic), 1)
        status = "cancelling" if entry.status == "cancelling" else (
            "finishing" if p.stage == "finishing" else "running"
        )
        if status == "cancelling":
            step = "Cancelling"
        elif p.stage == "running_tools" and p.current_tool:
            step = f"Turn {p.turn}/{p.max_turns}: running tool {p.current_tool}"
        elif p.stage == "thinking":
            step = f"Turn {p.turn}/{p.max_turns}: thinking"
        elif p.stage == "summarizing":
            step = "Summarizing results"
        elif p.stage == "finishing":
            step = "Finalizing and sending response"
        else:
            step = "Starting"
        return {
            "job_id": job["_id"],
            "title": job["title"],
            "status": status,
            "started_at": clock.stamp(job.get("at")),
            "elapsed_seconds": elapsed,
            "turn": p.turn,
            "max_turns": p.max_turns,
            "stage": p.stage,
            "current_step": step,
            "current_tool": p.current_tool,
            "recent_tools": list(p.recent_tools),
            "tools_count": p.tools_count,
            "updates": [
                {"text": u["text"], "at": clock.stamp(u.get("at"))}
                if isinstance(u, dict) else {"text": str(u), "at": ""}
                for u in p.updates
            ],
            "updates_pending": len(p._pending),
            "adopted": entry.adopted,
        }
