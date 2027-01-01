"""Things Mia does without being asked: scheduled tasks, her own research, her diary, writing first."""
import asyncio
import base64
import logging
import random
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from core import clock
from core.client import Answer, NotAllowed
from core.tools import Audio, ClientAction, Image, Voice

logger = logging.getLogger(__name__)

# A failed run is repeated after these delays (minutes); then a recurring task waits for its next regular time
RETRY_DELAYS_MINUTES = (2, 10, 30)
MIN_INTERVAL_MINUTES = 30
MAX_RUN_SECONDS = 25 * 60  # heavy podcast prep (search + Live TTS) can take ~15-20m
PREP_POLL_SECONDS = 20
DUE_POLL_SECONDS = 20


def _is_voice_only_task(task_desc: str) -> bool:
    low = (task_desc or "").lower()
    wants_voice = any(w in low for w in ("send_voice", "голосов", "подкаст", "аудио"))
    forbids_text = any(w in low for w in ("только аудио", "без текст", "only audio", "no text"))
    return wants_voice and forbids_text


def _strip_voice_only_text(task_desc: str, answer: Answer) -> Answer:
    if _is_voice_only_task(task_desc) and any(isinstance(item, Voice) for item in answer.outbox):
        if answer.text:
            logger.info("Stripping companion text from voice-only scheduled task (%d chars)", len(answer.text))
            answer.text = ""
    return answer


def _serialize_answer(answer: Answer, for_run_at: datetime) -> dict:
    """Encode an Answer (text + outbox media) for storage in MongoDB until delivery time."""
    items: list[dict[str, Any]] = []
    for item in answer.outbox:
        if isinstance(item, Voice):
            items.append({
                "type": "voice",
                "data": base64.b64encode(item.data).decode("ascii"),
                "text": item.text,
            })
        elif isinstance(item, Image):
            items.append({
                "type": "image",
                "data": base64.b64encode(item.data).decode("ascii"),
                "prompt": item.prompt,
                "caption": item.caption,
            })
        elif isinstance(item, Audio):
            items.append({
                "type": "audio",
                "title": item.title,
                "performer": item.performer,
                "path": item.path,
                "url": item.url,
                "caption": item.caption,
                "generated": item.generated,
            })
        elif isinstance(item, ClientAction):
            items.append({
                "type": "client_action",
                "name": item.name,
                "args": item.args,
            })
    return {
        "for_run_at": for_run_at.astimezone(timezone.utc).replace(tzinfo=None),
        "prepared_at": datetime.now(timezone.utc).replace(tzinfo=None),
        "text": answer.text,
        "outbox": items,
    }


def _deserialize_answer(doc: dict) -> Answer:
    """Rebuild an Answer previously serialized by `_serialize_answer`."""
    outbox: list[Any] = []
    for entry in doc.get("outbox") or []:
        kind = entry.get("type")
        if kind == "voice":
            outbox.append(Voice(base64.b64decode(entry["data"]), entry.get("text", "")))
        elif kind == "image":
            outbox.append(Image(
                base64.b64decode(entry["data"]),
                entry.get("prompt", ""),
                entry.get("caption", ""),
            ))
        elif kind == "audio":
            outbox.append(Audio(
                title=entry.get("title", ""),
                performer=entry.get("performer", ""),
                path=entry.get("path", ""),
                url=entry.get("url", ""),
                caption=entry.get("caption", ""),
                generated=bool(entry.get("generated", False)),
            ))
        elif kind == "client_action":
            outbox.append(ClientAction(entry["name"], dict(entry.get("args") or {})))
    return Answer(doc.get("text", ""), outbox)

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
        self._in_flight_prep: dict[str, asyncio.Task] = {}
        self._running = False

    async def start(self):
        """Start all background loops."""
        self._running = True
        self._tasks.append(asyncio.create_task(self._research_loop()))
        self._tasks.append(asyncio.create_task(self._messaging_loop()))
        self._tasks.append(asyncio.create_task(self._scheduled_tasks_loop()))
        self._tasks.append(asyncio.create_task(self._prepare_tasks_loop()))
        self._tasks.append(asyncio.create_task(self._diary_loop()))
        logger.info("Scheduler started (research + messaging + scheduled_tasks + prepare_tasks + diary loops)")

    async def stop(self):
        """Cancel all background tasks gracefully."""
        self._running = False
        for t in self._tasks:
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        for t in list(self._in_flight_prep.values()):
            t.cancel()
        self._tasks.clear()
        self._in_flight_prep.clear()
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
                await asyncio.sleep(DUE_POLL_SECONDS)

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Scheduled tasks loop error: {e}", exc_info=True)
                await asyncio.sleep(30)

    async def _prepare_tasks_loop(self):
        """Pre-generates answers/audio for tasks with `prepare_lead_minutes > 0` ahead of delivery."""
        await asyncio.sleep(15)

        while self._running:
            try:
                now_utc = datetime.now(timezone.utc)
                tasks_to_prepare = await self._db.get_tasks_to_prepare(now_utc)
                for task in tasks_to_prepare:
                    task_id = task.get("_id")
                    run_at = clock.utc(task.get("next_run_at"))
                    if not task_id or run_at is None:
                        continue
                    remaining = max(30.0, (run_at - datetime.now(timezone.utc)).total_seconds())
                    timeout = min(float(MAX_RUN_SECONDS), remaining + 60.0)
                    prep_coro = asyncio.create_task(self._prepare_scheduled_task(task))
                    self._in_flight_prep[task_id] = prep_coro
                    try:
                        await asyncio.wait_for(asyncio.shield(prep_coro), timeout=timeout)
                    except asyncio.TimeoutError:
                        prep_coro.cancel()
                        try:
                            await prep_coro
                        except (asyncio.CancelledError, Exception):
                            pass
                        logger.error(f"Pre-preparing task {task_id} timed out")
                        await self._handle_prep_failure(task, "Preparation took too long")
                    except Exception as pe:
                        logger.error(f"Error pre-preparing task {task_id}: {pe}", exc_info=True)
                    finally:
                        if self._in_flight_prep.get(task_id) is prep_coro:
                            self._in_flight_prep.pop(task_id, None)
                await asyncio.sleep(PREP_POLL_SECONDS)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Prepare tasks loop error: {e}", exc_info=True)
                await asyncio.sleep(30)

    async def _check_stop_signal(self, task: dict) -> bool:
        """Return True and cancel the recurring task if the user sent a plain stop phrase since last run."""
        if not task.get("is_recurring"):
            return False
        chat_id = task.get("chat_id")
        task_id = task.get("_id")
        try:
            since = clock.utc(task.get("last_run_at") or task.get("created_at"))
            for um in await self._db.get_recent_messages(chat_id, limit=3):
                sent_at = getattr(um.get("_id"), "generation_time", None)
                if um.get("role") != "user" or (since and sent_at and sent_at < since):
                    continue
                if is_stop_message(um.get("text")):
                    logger.warning(f"User in {chat_id} sent a stop message, cancelling scheduled task {task_id}")
                    await self._db.delete_scheduled_task(chat_id, task_id)
                    return True
        except Exception as se:
            logger.warning(f"Failed to check user stop signal: {se}")
        return False

    async def _build_scheduled_prompt(self, chat_id: Any, client: Any, task: dict) -> str:
        task_id = task.get("_id")
        task_desc = task.get("task_description", "")
        today_date_str = clock.now().strftime("%d.%m.%Y (%A)")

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

        wants_voice = any(w in task_desc.lower() for w in ["send_voice", "голосов", "подкаст", "аудио"])
        format_section = (
            "ФОРМАТ ОТВЕТА:\n"
            "- Задача требует отправки голосового сообщения/подкаста через инструмент send_voice.\n"
            "- НЕ дублируй текст подкаста или ссылки отдельным текстовым сообщением, если задача явно просит только аудио!\n"
            if wants_voice else
            f"ТРЕБОВАНИЯ К ФОРМАТИРОВАНИЮ:\n{client.formatting}\n"
        )

        prep_note = ""
        if task.get("prepare_lead_minutes"):
            target_local = clock.stamp(task.get("next_run_at"))
            prep_note = (
                f"\n⏱ РЕЖИМ ПРЕДПОДГОТОВКИ: ты готовишь выпуск заранее — планировщик сам удержит результат "
                f"и отправит его в чат ровно в {target_local} (время Одессы). Не извиняйся за опоздание и не упоминай подготовку.\n"
            )

        return (
            f"[⏰ НАПОМИНАНИЕ / ЗАДАЧА ПО РАСПИСАНИЮ]\n"
            f"ID задачи: {task_id}\n"
            f"Инструкция/задача: {task_desc}\n\n"
            f"📅 ТОЧНАЯ ДАТА СЕГОДНЯ: {today_date_str}\n\n"
            f"Сейчас наступило время выполнить эту задачу.\n"
            f"ОБЯЗАТЕЛЬНОЕ ПРАВИЛО: Если задача требует фактических данных (прогноз погоды, мировые новости, текущие события, праздники), перед ответом ОБЯЗАТЕЛЬНО используй инструмент веб-поиска (ask_grok), чтобы взять настоящие свежие данные на СЕГОДНЯ, а не придумывать цифры и события из головы.\n"
            f"СТРОЖАЙШАЯ ПРОВЕРКА ДАТЫ:\n"
            f"1. В запросе к ask_grok ОБЯЗАТЕЛЬНО указывай дату: 'новости за {today_date_str}' или 'события за последние 24 часа'.\n"
            f"2. Бери ТОЛЬКО свежие новости, опубликованные СЕГОДНЯ ({today_date_str}). Старые новости за вчера или прошлые дни КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНЫ к публикации!"
            f"{prep_note}"
            f"{dedup_section}\n"
            f"{format_section}\n"
            f"Обратись к участникам чата и выполни задачу естественно, дружелюбно и живо в своем характере (Миа). "
            f"Не упоминай системные теги и технический ID вслух, просто выполни задачу."
        )

    async def _prepare_scheduled_task(self, task: dict) -> bool:
        """Generate and store the answer ahead of `next_run_at` without locking the chat during generation."""
        task_id = task.get("_id")
        chat_id = task.get("chat_id")
        run_at = clock.utc(task.get("next_run_at"))
        if not chat_id or not task_id or not run_at:
            return False

        client = self._mia.client_for(chat_id)
        if not client:
            return False

        if not await client.can_send(chat_id):
            logger.debug(f"Skipping pre-preparation of {task_id}: not allowed to send to {chat_id}")
            return False

        if await self._check_stop_signal(task):
            return False

        logger.info(f"Pre-preparing scheduled task {task_id} for {clock.stamp(run_at)} (chat {chat_id})")
        try:
            chat = await self._db.get_chat_context(chat_id)
            prompt = await self._build_scheduled_prompt(chat_id, client, task)
            ctx = self._mia.context(chat, client, timestamp=clock.stamp(run_at))
            answer = await self._mia.agent.answer(ctx, prompt)
            if answer.failed or not (answer.text or answer.outbox):
                raise TaskRunFailed("The model gave no answer during preparation")
            answer = _strip_voice_only_text(task.get("task_description", ""), answer)
            payload = _serialize_answer(answer, run_at)
            saved = await self._db.save_prepared_scheduled_task(task_id, payload)
            if saved:
                logger.info(
                    f"Prepared scheduled task {task_id} ready for {clock.stamp(run_at)} "
                    f"(text={bool(answer.text)}, outbox={len(answer.outbox)})"
                )
            return saved
        except Exception as e:
            logger.error(f"Pre-preparation failed for task {task_id}: {e}", exc_info=not isinstance(e, TaskRunFailed))
            await self._handle_prep_failure(task, str(e))
            return False

    async def _handle_prep_failure(self, task: dict, error: str) -> None:
        now = datetime.now(timezone.utc)
        run_at = clock.utc(task.get("next_run_at"))
        retries = int(task.get("prep_retry_count") or 0)
        next_prep = None
        if run_at and retries < len(RETRY_DELAYS_MINUTES):
            candidate = now + timedelta(minutes=RETRY_DELAYS_MINUTES[retries])
            if candidate < run_at:
                next_prep = candidate
        await self._db.set_scheduled_task_prep_failed(
            task["_id"],
            error,
            next_prep_at=next_prep,
            prep_retry_count=retries + 1,
        )

    async def _execute_scheduled_task(self, task: dict):
        """Deliver a pre-prepared answer right on time, or generate on the spot if none is ready."""
        task_id = task.get("_id")
        chat_id = task.get("chat_id")
        if not chat_id or not task_id:
            logger.warning(f"Skipping malformed scheduled task: {task}")
            return
        task_desc = task.get("task_description", "")
        is_recurring = bool(task.get("is_recurring", False))
        interval_minutes = task.get("interval_minutes")
        run_at = clock.utc(task.get("next_run_at"))

        client = self._mia.client_for(chat_id)
        if not client:
            logger.debug(f"Task {task_id} waits: no client is running for chat {chat_id}")
            return

        # If pre-preparation is still finishing, wait for it once instead of starting a duplicate run.
        in_flight = self._in_flight_prep.get(task_id)
        if in_flight and not in_flight.done():
            logger.info(f"Task {task_id} reached delivery time while prep is finishing; awaiting prep...")
            try:
                await asyncio.wait_for(asyncio.shield(in_flight), timeout=180.0)
            except Exception as exc:
                logger.warning(f"In-flight prep for {task_id} did not finish cleanly: {exc}")
            refreshed = await self._db.scheduled_tasks.find_one({"_id": task_id, "status": "active"})
            if refreshed:
                task = refreshed
                run_at = clock.utc(task.get("next_run_at"))

        prepared = task.get("prepared") or {}
        prep_for = clock.utc(prepared.get("for_run_at"))
        has_prepared = bool(prepared and run_at and prep_for == run_at)
        # Keep the pre-generated voice/text on exact delivery if it was prepared for this run,
        # even if a retry happens after a transient Telegram error.
        if not has_prepared and task.get("scheduled_for"):
            orig_for = clock.utc(task.get("scheduled_for"))
            has_prepared = bool(prepared and orig_for and prep_for == orig_for)

        logger.info(
            f"Executing scheduled task {task_id} for chat {chat_id} "
            f"(prepared={has_prepared}): {task_desc[:120]}"
        )
        if not await client.can_send(chat_id):
            await self._reschedule_failed(task, "Not allowed to send messages to this chat", retry=False)
            return

        # A plain "stop" sent after the previous run switches a recurring task off
        if await self._check_stop_signal(task):
            return

        delivered = 0
        try:
            # Deliver pre-generated answer instantly at due time without calling the model again.
            if has_prepared:
                answer = _strip_voice_only_text(task_desc, _deserialize_answer(prepared))
                async with self._mia.lock(chat_id):
                    chat = await self._db.get_chat_context(chat_id)
                    if answer.failed or not (answer.text or answer.outbox):
                        raise TaskRunFailed("The model gave no answer")
                    delivered = await self._mia.send(client, chat, answer)
            else:
                async with self._mia.lock(chat_id):
                    chat = await self._db.get_chat_context(chat_id)
                    prompt = await self._build_scheduled_prompt(chat_id, client, task)
                    ctx = self._mia.context(chat, client, timestamp=clock.stamp(datetime.now(timezone.utc)))
                    answer = await self._mia.agent.answer(ctx, prompt)
                    if answer.failed or not (answer.text or answer.outbox):
                        raise TaskRunFailed("The model gave no answer")
                    answer = _strip_voice_only_text(task_desc, answer)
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
