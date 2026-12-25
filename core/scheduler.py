"""Things Mia does without being asked: scheduled tasks, her own research, her diary, writing first."""
import asyncio
import logging
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from core import clock
from core.client import NotAllowed

logger = logging.getLogger(__name__)

# A failed run is repeated after these delays (minutes); then a recurring task waits for its next regular time
RETRY_DELAYS_MINUTES = (2, 10, 30)
MIN_INTERVAL_MINUTES = 30
MAX_RUN_SECONDS = 20 * 60  # one task that hangs must not stop all the others

# Only a message that consists of nothing else stops a recurring task. Anything longer is for the model,
# which has delete_scheduled_task: "stop" inside a sentence must not cancel somebody's reminder.
STOP_PHRASES = {"стоп", "stop", "хватит", "отмена", "отмени", "выключи", "не пиши", "выключи спам", "заебала", "задолбала"}


class TaskRunFailed(Exception):
    """Nothing reached the chat, so the run may be repeated."""


def next_regular_run(anchor: Optional[datetime], interval_minutes: int, now: datetime) -> datetime:
    """The next run after `now`, counted from the planned time so that the schedule does not drift."""
    minutes = max(int(interval_minutes), MIN_INTERVAL_MINUTES)
    anchor = clock.utc(anchor) or now
    if minutes % 1440 == 0:
        # Daily tasks keep their local hour when the clocks change
        local = anchor.astimezone(clock.HOME)
        while local.astimezone(timezone.utc) <= now:
            local += timedelta(minutes=minutes)
        return local.astimezone(timezone.utc)
    step = timedelta(minutes=minutes)
    return anchor + step * max(0, (now - anchor) // step + 1)


def is_stop_message(text: str) -> bool:
    text = re.sub(r"^\*\[В ответ на .*?\]\*\n", "", text or "", flags=re.S)  # reply context
    text = re.sub(r"^\[[^\]]*\]:\s*", "", text)  # sender name in groups
    text = re.sub(r"[^\w\s]", " ", text.lower())
    words = [w for w in text.split() if w not in {"миа", "мия", "mia"}]
    return " ".join(words) in STOP_PHRASES


class Scheduler:
    """Background loops. Research and first messages wait while Mia sleeps (`proactive.awake_*` settings).

    Settings are read again on every round, so changes work without a restart.
    """

    def __init__(self, mia: Any, proactive: Any = None, diary: Any = None):
        self._mia = mia
        self._db = mia.db
        self._proactive = proactive
        self._diary = diary
        self._tasks: list = []
        self._running = False

    async def start(self):
        """Start all background loops."""
        self._running = True
        self._tasks.append(asyncio.create_task(self._research_loop()))
        self._tasks.append(asyncio.create_task(self._messaging_loop()))
        self._tasks.append(asyncio.create_task(self._scheduled_tasks_loop()))
        self._tasks.append(asyncio.create_task(self._diary_loop()))
        logger.info("Scheduler started (research + messaging + scheduled_tasks + diary loops)")

    async def stop(self):
        """Cancel all background tasks gracefully."""
        self._running = False
        for t in self._tasks:
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        self._tasks.clear()
        logger.info("Scheduler stopped")

    async def _get_proactive_config(self) -> dict:
        settings = await self._db.get_system_settings()
        return settings.get("proactive", {})

    def _is_awake(self, cfg: dict) -> bool:
        """Check if current Odessa time is within Mia's awake hours."""
        now = clock.now()
        awake_start = cfg.get("awake_hour_start", 9)
        awake_end = cfg.get("awake_hour_end", 0)  # 0 = midnight

        current_hour = now.hour

        if awake_start < awake_end:
            # Simple range, e.g. 9..22
            return awake_start <= current_hour < awake_end
        else:
            # Wraps past midnight, e.g. 9..0 means 9:00–23:59
            # awake_end=0 means she sleeps at midnight
            return current_hour >= awake_start or current_hour < awake_end

    def _seconds_until_awake(self, cfg: dict) -> float:
        """Calculate seconds until the next awake_hour_start in Odessa time."""
        now = clock.now()
        awake_start = cfg.get("awake_hour_start", 9)

        # Build next wake-up datetime
        wake_up = now.replace(hour=awake_start, minute=0, second=0, microsecond=0)
        if wake_up <= now:
            wake_up += timedelta(days=1)

        delta = (wake_up - now).total_seconds()
        # Add 1-5 min jitter so it doesn't fire exactly at :00
        delta += random.random() * 240 + 60
        return delta

    async def _research_loop(self):
        """Periodically runs web research cycles (only during awake hours)."""
        # Initial delay: wait 60-120 seconds after boot so the bot is fully ready
        await asyncio.sleep(60 + random.random() * 60)

        while self._running:
            try:
                cfg = await self._get_proactive_config()

                # Check if Mia is "awake"
                if not self._is_awake(cfg):
                    sleep_secs = self._seconds_until_awake(cfg)
                    logger.info(f"Proactive research: Mia is sleeping, waiting {sleep_secs / 3600:.1f}h until she wakes up")
                    await asyncio.sleep(sleep_secs)
                    continue

                if cfg.get("research_enabled", True):
                    logger.info("Proactive research loop: starting cycle...")
                    success = await self._proactive.do_research_cycle()
                    logger.info(f"Proactive research loop: cycle {'succeeded' if success else 'failed/skipped'}")

                interval_hours = cfg.get("research_interval_hours", 4)
                # Add ±15% jitter to avoid deterministic patterns
                jitter = interval_hours * 0.15 * (random.random() * 2 - 1)
                sleep_seconds = (interval_hours + jitter) * 3600
                sleep_seconds = max(sleep_seconds, 300)  # Minimum 5 minutes

                logger.info(f"Proactive research: sleeping {sleep_seconds / 3600:.1f} hours until next cycle")
                await asyncio.sleep(sleep_seconds)

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Proactive research loop error: {e}", exc_info=True)
                await asyncio.sleep(300)  # Wait 5 min on error before retry

    async def _diary_loop(self):
        """Continues the diary while Mia is awake. The first entry of the morning covers the night."""
        await asyncio.sleep(20)
        while self._running:
            try:
                cfg = await self._get_proactive_config()
                if cfg.get("diary_enabled", True) and self._is_awake(cfg):
                    await asyncio.wait_for(self._diary.write(), MAX_RUN_SECONDS)
            except Exception as e:
                logger.warning(f"The diary has to wait: {e!r}")
            await asyncio.sleep(900)

    async def _messaging_loop(self):
        """Periodically checks if Mia wants to message anyone (only during awake hours)."""
        # Initial delay: wait 3-5 minutes so all services are initialized
        await asyncio.sleep(180 + random.random() * 120)

        while self._running:
            try:
                cfg = await self._get_proactive_config()

                # Check if Mia is "awake"
                if not self._is_awake(cfg):
                    sleep_secs = self._seconds_until_awake(cfg)
                    logger.info(f"Proactive messaging: Mia is sleeping, waiting {sleep_secs / 3600:.1f}h until she wakes up")
                    await asyncio.sleep(sleep_secs)
                    continue

                if cfg.get("messaging_enabled", True):
                    logger.info("Proactive messaging loop: starting cycle...")
                    sent = await self._proactive.do_messaging_cycle()
                    logger.info(f"Proactive messaging loop: sent {sent} messages")

                interval_hours = cfg.get("messaging_check_interval_hours", 1.5)
                jitter = interval_hours * 0.15 * (random.random() * 2 - 1)
                sleep_seconds = (interval_hours + jitter) * 3600
                sleep_seconds = max(sleep_seconds, 300)

                logger.info(f"Proactive messaging: sleeping {sleep_seconds / 3600:.1f} hours until next cycle")
                await asyncio.sleep(sleep_seconds)

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Proactive messaging loop error: {e}", exc_info=True)
                await asyncio.sleep(300)

    # --- Scheduled Tasks Engine ---

    async def _scheduled_tasks_loop(self):
        """Periodically checks and executes user-scheduled tasks."""
        # Initial delay to ensure everything is connected and bot is polling
        await asyncio.sleep(10)

        while self._running:
            try:
                now_utc = datetime.now(timezone.utc)
                due_tasks = await self._db.get_due_scheduled_tasks(now_utc)

                for task in due_tasks:
                    try:
                        await asyncio.wait_for(self._execute_scheduled_task(task), MAX_RUN_SECONDS)
                    except asyncio.TimeoutError:
                        logger.error(f"Scheduled task {task.get('_id')} took too long and was given up")
                        await self._reschedule_failed(task, "Took too long")
                    except Exception as te:
                        logger.error(f"Error executing scheduled task {task.get('_id')}: {te}", exc_info=True)

                # Poll every 20 seconds for due tasks
                await asyncio.sleep(20)

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Scheduled tasks loop error: {e}", exc_info=True)
                await asyncio.sleep(30)

    async def _execute_scheduled_task(self, task: dict):
        """Executes a single scheduled task by asking the model and delivering the result to the chat."""
        task_id = task.get("_id")
        chat_id = task.get("chat_id")
        if not chat_id or not task_id:
            logger.warning(f"Skipping malformed scheduled task: {task}")
            return
        task_desc = task.get("task_description", "")
        is_recurring = bool(task.get("is_recurring", False))
        interval_minutes = task.get("interval_minutes")

        client = self._mia.client_for(chat_id)
        if not client:
            logger.debug(f"Task {task_id} waits: no client is running for chat {chat_id}")
            return

        logger.info(f"Executing scheduled task {task_id} for chat {chat_id}: {task_desc}")
        if not await client.can_send(chat_id):
            await self._reschedule_failed(task, "Not allowed to send messages to this chat", retry=False)
            return

        # A plain "stop" sent after the previous run switches a recurring task off
        if is_recurring:
            try:
                since = clock.utc(task.get("last_run_at") or task.get("created_at"))
                for um in await self._db.get_recent_messages(chat_id, limit=3):
                    sent_at = getattr(um.get("_id"), "generation_time", None)
                    if um.get("role") != "user" or (since and sent_at and sent_at < since):
                        continue
                    if is_stop_message(um.get("text")):
                        logger.warning(f"User in {chat_id} sent a stop message, cancelling scheduled task {task_id}")
                        await self._db.delete_scheduled_task(chat_id, task_id)
                        return
            except Exception as se:
                logger.warning(f"Failed to check user stop signal: {se}")

        today_date_str = clock.now().strftime("%d.%m.%Y (%A)")

        # Check previous messages for deduplication
        last_task_output = ""
        try:
            prev_msgs = await self._db.get_recent_messages(chat_id, limit=25)
            for m in reversed(prev_msgs):
                if m.get("role") == "model" and any(w in m.get("text", "").lower() for w in ["сводка", "дайджест", "новост", "погод", "праздник", "вечерняя"]):
                    last_task_output = m.get("text", "")
                    break
        except Exception as ee:
            logger.warning(f"Could not fetch previous task output for deduplication: {ee}")

        dedup_section = ""
        if last_task_output:
            dedup_section = (
                f"\n\n[⚠️ ВАЖНО — ПРЕДЫДУЩАЯ СВОДКА, КОТОРУЮ ТЫ УЖЕ ПРИСЫЛАЛА РАНЕЕ]:\n"
                f"{last_task_output[:1500]}\n\n"
                f"СТРОЖАЙШЕЕ ПРАВИЛО ПРОТИВ ДУБЛЕЙ:\n"
                f"НЕ ПОВТОРЯЙ события, новости или происшествия, которые уже были в твоей предыдущей сводке выше! "
                f"Через ask_grok найди СВЕЖИЕ, НОВЫЕ события и факты за сегодняшний день, о которых чат ещё не слышал.\n"
            )

        # Check if task requests audio/voice only so we don't force HTML formatting instructions
        wants_voice = any(w in task_desc.lower() for w in ["send_voice", "голосов", "подкаст", "аудио"])
        format_section = (
            "ФОРМАТ ОТВЕТА:\n"
            "- Задача требует отправки голосового сообщения/подкаста через инструмент send_voice.\n"
            "- НЕ дублируй текст подкаста или ссылки отдельным текстовым сообщением, если задача явно просит только аудио!\n"
            if wants_voice else
            f"ТРЕБОВАНИЯ К ФОРМАТИРОВАНИЮ:\n{client.formatting}\n"
        )

        # Construct prompt for the model
        prompt = (
            f"[⏰ НАПОМИНАНИЕ / ЗАДАЧА ПО РАСПИСАНИЮ]\n"
            f"ID задачи: {task_id}\n"
            f"Инструкция/задача: {task_desc}\n\n"
            f"📅 ТОЧНАЯ ДАТА СЕГОДНЯ: {today_date_str}\n\n"
            f"Сейчас наступило время выполнить эту задачу.\n"
            f"ОБЯЗАТЕЛЬНОЕ ПРАВИЛО: Если задача требует фактических данных (прогноз погоды, мировые новости, текущие события, праздники), перед ответом ОБЯЗАТЕЛЬНО используй инструмент веб-поиска (ask_grok), чтобы взять настоящие свежие данные на СЕГОДНЯ, а не придумывать цифры и события из головы.\n"
            f"СТРОЖАЙШАЯ ПРОВЕРКА ДАТЫ:\n"
            f"1. В запросе к ask_grok ОБЯЗАТЕЛЬНО указывай дату: 'новости за {today_date_str}' или 'события за последние 24 часа'.\n"
            f"2. Бери ТОЛЬКО свежие новости, опубликованные СЕГОДНЯ ({today_date_str}). Старые новости за вчера или прошлые дни КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНЫ к публикации!"
            f"{dedup_section}\n"
            f"{format_section}\n"
            f"Обратись к участникам чата и выполни задачу естественно, дружелюбно и живо в своем характере (Миа). "
            f"Не упоминай системные теги и технический ID вслух, просто выполни задачу."
        )

        delivered = 0
        try:
            async with self._mia.lock(chat_id):
                # Read inside the lock: the chat may have moved on while the task was waiting
                chat = await self._db.get_chat_context(chat_id)
                ctx = self._mia.context(chat, client, timestamp=clock.stamp(datetime.now(timezone.utc)))
                answer = await self._mia.agent.answer(ctx, prompt)
                if answer.failed or not (answer.text or answer.outbox):
                    raise TaskRunFailed("The model gave no answer")
                delivered = await self._mia.send(client, chat, answer)
        except NotAllowed as e:
            await self._reschedule_failed(task, str(e), retry=False)
            return
        except Exception as e:
            logger.error(f"Scheduled task {task_id} failed: {e}", exc_info=not isinstance(e, TaskRunFailed))
            await self._reschedule_failed(task, str(e))
            return

        next_run = None
        if is_recurring and interval_minutes:
            anchor = task.get("scheduled_for") or task.get("next_run_at")
            next_run = next_regular_run(anchor, interval_minutes, datetime.now(timezone.utc))
        await self._db.update_scheduled_task_after_run(
            task_id=task_id,
            next_run_at=next_run,
            is_recurring=bool(next_run)
        )
        logger.info(f"Scheduled task {task_id} done, {delivered} message(s). Next run: {next_run.isoformat() if next_run else 'none'}")

    async def _reschedule_failed(self, task: dict, error: str, retry: bool = True):
        """Repeat a failed run soon; a recurring task is never given up, a one-time one ends as `failed`."""
        now = datetime.now(timezone.utc)
        anchor = clock.utc(task.get("scheduled_for") or task.get("next_run_at")) or now
        failures = int(task.get("retry_count") or 0)
        regular = None
        if task.get("is_recurring") and task.get("interval_minutes"):
            regular = next_regular_run(anchor, task["interval_minutes"], now)

        if failures < len(RETRY_DELAYS_MINUTES) and (retry or not regular):
            retry_at = now + timedelta(minutes=RETRY_DELAYS_MINUTES[failures])
            if not regular or retry_at < regular:
                logger.info(f"Scheduled task {task['_id']}: retry {failures + 1} at {retry_at.isoformat()}")
                await self._db.set_scheduled_task_failed(task["_id"], error, next_run_at=retry_at,
                                                         scheduled_for=anchor, retry_count=failures + 1)
                return
        logger.warning(f"Scheduled task {task['_id']}: giving up this run, next regular one: {regular}")
        await self._db.set_scheduled_task_failed(task["_id"], error, next_run_at=regular)
