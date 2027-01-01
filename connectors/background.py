"""Long work that Mia does while the conversation goes on. `core/jobs.py` does it."""
from typing import Optional

from core.tools import Connector, Context, tool


class Background(Connector):
    name = "background"

    async def prompt(self, ctx: Context) -> str:
        statuses = ctx.jobs.statuses(ctx.chat.id) if ctx.jobs else []
        if not statuses:
            return ""
        if ctx.aloud:
            lines = "\n".join(
                f"- ID '{s['job_id']}': {s['title']} ({s['current_step']}, {int(s['elapsed_seconds'])}s)"
                for s in statuses
            )
            return (
                "--- WHAT YOU ARE DOING IN THE BACKGROUND FOR THIS CHAT ---\n"
                f"{lines}\nThe results will come as separate messages to the text chat. Do not start the same thing again. "
                "If you are asked how it is going, answer honestly based on this status."
            )
        lines = []
        for s in statuses:
            parts = [
                f"status: {s['status']}",
                f"elapsed: {int(s['elapsed_seconds'])}s",
                s["current_step"],
            ]
            if s["updates"]:
                parts.append(f"clarifications: {len(s['updates'])}")
            lines.append(f"- ID '{s['job_id']}': {s['title']} ({'; '.join(parts)})")
        joined = "\n".join(lines)
        return (
            "--- WHAT YOU ARE DOING IN THE BACKGROUND FOR THIS CHAT ---\n"
            f"{joined}\n"
            "The results will come as separate messages. Do not start the same thing again.\n"
            "CRITICAL RULES FOR ACTIVE BACKGROUND JOBS:\n"
            "- If the person asks about progress or how it is going, call `get_background_job_status` to get fresh details "
            "(elapsed time, current step, tools used, clarifications) and answer honestly based on real progress.\n"
            "- If the person adds a clarification, preference, format change, or extra requirement for a running job "
            "(e.g., 'also send as audio', 'focus on X', 'skip Y'), you MUST call `update_background_job(job_id, instruction)` "
            "to deliver it to the running job. NEVER just promise in words without calling the tool! "
            "If `update_background_job` returns an error (already finished or on its final step), say so honestly or start a new job if needed.\n"
            "- If the person asks to stop/cancel a job, call `cancel_background_job(job_id)`."
        )

    @tool(in_voice=True)
    async def start_background_job(self, ctx: Context, title: str, request: str) -> dict:
        """Do something long in the background while you go on talking: deep research, comparing many sources, a long report, several slow steps in a row.
        Use it whenever the work will clearly take more than a minute. You get the result later and send it as a separate message by yourself.
        Quick questions, a single search or one picture do not belong here: answer those at once.
        After calling this tool, tell the person in one short sentence what you have started. Do not give the result now and do not name a time.
        Args:
            title: A few words on what you are doing, in the language of the conversation.
            request: Everything needed to do it without asking again: the question, the details and wishes of the person, the expected form of the result.
        """
        if not ctx.jobs:
            return {"error": "Not possible here, do it now."}
        job_id = await ctx.jobs.start(ctx, title, request)
        if not job_id:
            return {"error": "You are doing too many things in this chat already. Finish one of them first."}
        return {"result": "Started. The result will come later as a separate message.", "job_id": job_id}

    @tool
    async def get_background_job_status(self, ctx: Context, job_id: Optional[str] = None) -> dict:
        """Check live progress and status of active background jobs in this chat: elapsed time, current step/turn, recent tools called, and passed clarifications.
        Call this when asked how a background task is going, or to look up job details before updating or cancelling.
        Args:
            job_id: Optional ID of a specific background job. If omitted, returns all active background jobs in this chat.
        """
        if not ctx.jobs:
            return {"error": "Background jobs are not available here."}
        if job_id:
            info = ctx.jobs.status(ctx.chat.id, job_id.strip())
            if not info:
                return {"error": f"There is no active background job '{job_id}' in this chat (it may have already finished or been cancelled)."}
            return info
        jobs = ctx.jobs.statuses(ctx.chat.id)
        return {"jobs": jobs, "count": len(jobs)}

    @tool
    async def update_background_job(self, ctx: Context, job_id: str, instruction: str) -> dict:
        """Send a clarification, correction, or additional requirement to an already running background job in this chat.
        Call this whenever the user adds new details or format wishes to a task already running in the background (including auto-detached jobs).
        Args:
            job_id: The ID of the active background job to update.
            instruction: Clear instruction or clarification to pass to the running job.
        """
        if not ctx.jobs:
            return {"error": "Background jobs are not available here."}
        text = (instruction or "").strip()
        if not text:
            return {"error": "Instruction cannot be empty."}
        return await ctx.jobs.update(ctx.chat.id, job_id.strip(), text)

    @tool
    async def cancel_background_job(self, ctx: Context, job_id: str) -> dict:
        """Stop something that you are doing in the background, because the person does not need it any more.
        Args:
            job_id: The ID from the list of what you are doing in the background.
        """
        if ctx.jobs and await ctx.jobs.cancel(ctx.chat.id, job_id.strip()):
            return {"result": "Stopped."}
        return {"error": "There is no such job in this chat."}
