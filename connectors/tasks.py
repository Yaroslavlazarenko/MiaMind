"""Reminders and repeated tasks. `core/scheduler.py` runs them when their time comes."""
from typing import Optional

from core import clock
from core.tools import Connector, Context, tool


class Tasks(Connector):
    name = "tasks"

    async def prompt(self, ctx: Context) -> str:
        tasks = [] if ctx.aloud else await ctx.db.get_scheduled_tasks(ctx.chat.id)
        if not tasks:
            return ""
        lines = "\n".join(
            f"- ID '{t['_id']}': {t.get('task_description', '')} (recurring: {t.get('is_recurring', False)}, interval: {t.get('interval_minutes')}m)"
            for t in tasks)
        return (
            "--- ACTIVE SCHEDULED TASKS IN THIS CHAT ---\n"
            "These recurring tasks are currently active for this chat in the background:\n"
            f"{lines}\n"
            "CRITICAL RULE: If the user asks to stop, cancel, turn off, or stop spamming/reminding, you MUST call `delete_scheduled_task(task_id)` to cancel it in the database! "
            "Do not just say 'okay' in words without calling the tool, otherwise the background scheduler will continue sending messages.\n---")

    @tool
    async def schedule_task(self, ctx: Context, task_description: str, delay_minutes: Optional[int] = None,
                            run_at_datetime: Optional[str] = None, is_recurring: bool = False,
                            interval_minutes: Optional[int] = None) -> dict:
        """Schedule a future task or reminder for yourself (Mia) to perform in this chat.
        When the scheduled time arrives, you will wake up and send a response/action to the chat.
        Use this when the user asks you to remind them of something, send a message in the future, or repeat an action periodically.
        Args:
            task_description: Detailed instruction of what to do/say when triggered (e.g., 'Напомни размяться и выпить воды', 'Пожелай доброго утра и расскажи анекдот').
            delay_minutes: Optional. Run once after this many minutes from now (e.g., 15, 60, 120).
            run_at_datetime: Optional. Specific time or date to run (e.g., '09:00', '2026-09-05 14:00', ISO format). Interpreted in local Odessa time (Europe/Kyiv).
            is_recurring: Set to True for periodic/recurring tasks, False for one-time tasks.
            interval_minutes: Required if is_recurring=True. Repeat interval in minutes. NOTE: Minimum allowed interval is 30 minutes to prevent spam. E.g., 60 (hourly), 1440 (daily).
        """
        person = ctx.sender
        return await ctx.db.create_scheduled_task(
            chat_id=ctx.chat.id, is_group=ctx.chat.is_group,
            creator_user_id=person.id if person else 0,
            creator_name=(person.username or person.first_name if person else "") or "User",
            task_description=task_description, delay_minutes=delay_minutes, run_at_datetime=run_at_datetime,
            is_recurring=is_recurring, interval_minutes=interval_minutes)

    @tool
    async def list_scheduled_tasks(self, ctx: Context) -> dict:
        """View all currently active scheduled tasks and reminders in this chat.
        Call this when the user asks what tasks, reminders, or schedules are set up.
        """
        tasks = [{
            "task_id": t["_id"], "description": t.get("task_description", ""),
            "next_run_at": f"{clock.stamp(t.get('next_run_at'))} (время Одессы)",
            "is_recurring": t.get("is_recurring", False), "interval_minutes": t.get("interval_minutes"),
            "creator": t.get("creator_name", "User"),
        } for t in await ctx.db.get_scheduled_tasks(ctx.chat.id)]
        return {"tasks": tasks, "count": len(tasks)}

    @tool
    async def delete_scheduled_task(self, ctx: Context, task_id: str) -> dict:
        """Cancel and delete an existing scheduled task or reminder in this chat by its ID.
        If you do not know the task ID, call list_scheduled_tasks first.
        Args:
            task_id: The exact ID of the task to cancel (e.g. 'task_a1b2c3').
        """
        if await ctx.db.delete_scheduled_task(ctx.chat.id, task_id.strip()):
            return {"result": f"Задача '{task_id}' успешно отменена и удалена."}
        return {"error": f"Задача с ID '{task_id}' не найдена в этом чате или уже завершена."}

    @tool
    async def edit_scheduled_task(self, ctx: Context, task_id: str, new_description: Optional[str] = None,
                                  new_interval_minutes: Optional[int] = None) -> dict:
        """Modify an existing scheduled task or reminder (e.g. update instructions, add links/sources, or change recurrence interval).
        Args:
            task_id: The ID of the task to edit (e.g. 'task_1b7803'). If unknown, call list_scheduled_tasks first.
            new_description: The updated instructions for what to do when the task runs.
            new_interval_minutes: Optional updated repeat interval in minutes (minimum 30 minutes).
        """
        interval = max(30, new_interval_minutes) if new_interval_minutes is not None else None
        if await ctx.db.edit_scheduled_task(chat_id=ctx.chat.id, task_id=task_id.strip(),
                                            new_description=new_description, new_interval_minutes=interval):
            return {"result": f"Задача '{task_id}' успешно обновлена."}
        return {"error": f"Задача с ID '{task_id}' не найдена среди активных задач в этом чате."}
