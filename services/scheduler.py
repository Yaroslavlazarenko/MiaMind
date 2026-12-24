import asyncio
import logging
import random
from datetime import datetime, timezone, timedelta
from typing import Optional

logger = logging.getLogger(__name__)

# Mia's timezone (Odessa, Ukraine)
try:
    from zoneinfo import ZoneInfo
    ODESSA_TZ = ZoneInfo("Europe/Kyiv")
except Exception:
    ODESSA_TZ = timezone(timedelta(hours=3))


class ProactiveScheduler:
    """
    Asyncio-based background scheduler that runs proactive research
    and messaging loops alongside the main aiogram polling loop.

    Respects Mia's daily schedule — proactive actions only happen
    during her "awake" hours (default 9:00–00:00 Odessa time).

    Reads intervals from system_settings on every tick, so changes
    via the admin panel take effect on the next wake-up.
    """

    def __init__(self, db_manager, proactive_service, bot=None):
        self._db = db_manager
        self._proactive = proactive_service
        self._bot = bot or getattr(proactive_service, "_bot", None)
        self._tasks: list = []
        self._running = False

    async def start(self):
        """Start all background loops."""
        self._running = True
        self._tasks.append(asyncio.create_task(self._research_loop()))
        self._tasks.append(asyncio.create_task(self._messaging_loop()))
        self._tasks.append(asyncio.create_task(self._scheduled_tasks_loop()))
        logger.info("ProactiveScheduler started (research + messaging + scheduled_tasks loops)")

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
        logger.info("ProactiveScheduler stopped")

    async def _get_proactive_config(self) -> dict:
        settings = await self._db.get_system_settings()
        return settings.get("proactive", {})

    def _is_awake(self, cfg: dict) -> bool:
        """Check if current Odessa time is within Mia's awake hours."""
        now = datetime.now(ODESSA_TZ)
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
        now = datetime.now(ODESSA_TZ)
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
                        await self._execute_scheduled_task(task)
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
        """Executes a single scheduled task by triggering Gemini and delivering the result to the chat."""
        task_id = task.get("_id")
        chat_id = task.get("chat_id")
        if not chat_id or not task_id:
            logger.warning(f"Skipping malformed scheduled task: {task}")
            return
        chat_id = int(chat_id)
        task_desc = task.get("task_description", "")
        is_recurring = bool(task.get("is_recurring", False))
        interval_minutes = task.get("interval_minutes")

        logger.info(f"Executing scheduled task {task_id} for chat {chat_id}: {task_desc}")

        if not self._bot:
            logger.error("Bot instance not available in ProactiveScheduler")
            return

        # Pre-flight check: verify bot can actually send messages in this chat
        try:
            from bot.handlers import can_bot_send_messages
            if not await can_bot_send_messages(self._bot, chat_id):
                logger.warning(f"Cannot send message to chat {chat_id}: bot lacks permissions. Skipping task {task_id}")
                await self._db.update_scheduled_task_after_run(
                    task_id=task_id,
                    next_run_at=None,
                    is_recurring=False,
                    error="Bot lacks permissions to send messages to chat"
                )
                return
        except Exception as pe:
            logger.warning(f"Permission check failed for {chat_id}: {pe}")

        # Pre-flight check: if user recently told the bot to stop / cancel / shut up in this chat, cancel the task!
        try:
            recent_user_msgs = await self._db.get_recent_messages(chat_id, limit=3)
            for um in reversed(recent_user_msgs):
                if um.get("role") == "user":
                    u_text = (um.get("text") or "").lower().strip()
                    stop_triggers = ["стоп", "stop", "хватит", "отмени", "не пиши", "выключи спам", "выключи", "отмена", "заебал", "задолбал"]
                    if any(st in u_text for st in stop_triggers):
                        logger.warning(f"User in {chat_id} sent stop signal ('{u_text}'), cancelling scheduled task {task_id}")
                        await self._db.update_scheduled_task_after_run(
                            task_id=task_id,
                            next_run_at=None,
                            is_recurring=False,
                            error=f"Cancelled automatically due to user stop signal: '{u_text}'"
                        )
                        return
        except Exception as se:
            logger.warning(f"Failed to check user stop signal: {se}")

        # Resolve chat context
        chat_context = await self._db.get_chat_context(chat_id)
        if not chat_context:
            logger.error(f"Could not resolve chat context for chat {chat_id}")
            return

        from datetime import datetime, timezone, timedelta
        odessa_tz = timezone(timedelta(hours=3))
        now_local = datetime.now(odessa_tz)
        today_date_str = now_local.strftime("%d.%m.%Y (%A)")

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
            f"ФОРМАТ ОТВЕТА:\n"
            f"- Задача требует отправки голосового сообщения/подкаста через инструмент send_voice.\n"
            f"- НЕ дублируй текст подкаста или ссылки отдельным текстовым сообщением, если задача явно просит только аудио!\n"
            if wants_voice else
            f"ТРЕБОВАНИЯ К ФОРМАТИРОВАНИЮ (СТРОГО TELEGRAM HTML):\n"
            f"- Используй теги Telegram HTML: <b>жирный заголовок</b>, <i>курсив</i>.\n"
            f"- Ссылки на первоисточники делай СТРОГО через тег: <a href=\"URL\">Название источника</a> (никогда не пиши [текст](url) в Markdown!).\n"
            f"- Пункты оформляй красиво через эмодзи или маркеры •.\n"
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

        from services.ai_service import get_ai_service
        from core.engine.tool_executor import ToolExecutorService
        from bot.handlers import _get_generation_lock, _extract_photo_meta, split_and_balance_html
        import html

        ai_service = get_ai_service()

        class _ScheduledMessageAdapter:
            """Minimal aiogram.Message-compatible adapter for ToolExecutorService in scheduled tasks."""
            def __init__(self, bot, chat_id: int, is_group: bool):
                self.bot = bot
                self.chat = type("Chat", (), {"id": chat_id, "type": "supergroup" if is_group else "private"})()
                self.message_id = 0

            async def answer(self, text, **kwargs):
                return await self.bot.send_message(chat_id=self.chat.id, text=text, **kwargs)

            async def answer_voice(self, voice, **kwargs):
                return await self.bot.send_voice(chat_id=self.chat.id, voice=voice, **kwargs)

            async def answer_photo(self, photo, **kwargs):
                return await self.bot.send_photo(chat_id=self.chat.id, photo=photo, **kwargs)

            async def answer_audio(self, audio, **kwargs):
                return await self.bot.send_audio(chat_id=self.chat.id, audio=audio, **kwargs)

            async def answer_sticker(self, sticker, **kwargs):
                return await self.bot.send_sticker(chat_id=self.chat.id, sticker=sticker, **kwargs)

        try:
            lock = _get_generation_lock(chat_id)
            async with lock:
                sender_info = {
                    "bot": self._bot,
                    "chat_id": chat_id,
                    "message_id": 0,
                    "timestamp": now_local.strftime("%Y-%m-%d %H:%M"),
                }
                response_text, tool_calls = await ai_service.generate_response(
                    text=prompt,
                    chat_context=chat_context,
                    sender_info=sender_info,
                )

                logger.info(
                    f"Scheduled task {task_id} AI returned: response_text={repr(response_text[:150]) if response_text else 'EMPTY'}, "
                    f"tool_calls={len(tool_calls)}"
                )

                db_response_text = ""
                bot_msg_to_save = None
                if tool_calls:
                    adapter_msg = _ScheduledMessageAdapter(self._bot, chat_id, chat_context.is_group)
                    db_response_text, bot_msg_to_save, _, _, response_text = (
                        await ToolExecutorService.execute_local_tools(
                            adapter_msg, chat_context, tool_calls, response_text
                        )
                    )

                ts_str = datetime.now(ODESSA_TZ).strftime("%Y-%m-%d %H:%M")

                sent_msg = None
                if response_text:
                    parts = split_and_balance_html(response_text)
                    for part in parts:
                        try:
                            sent_msg = await self._bot.send_message(
                                chat_id=chat_id,
                                text=part,
                                parse_mode="HTML"
                            )
                        except Exception:
                            safe_part = html.escape(part)
                            sent_msg = await self._bot.send_message(
                                chat_id=chat_id,
                                text=safe_part
                            )

                # Record text message into history
                if sent_msg and response_text:
                    await chat_context.add_message(
                        role="model",
                        text=response_text,
                        message_id=sent_msg.message_id,
                        timestamp=ts_str
                    )

                # Record local tool output (e.g. voice, photo, sticker, music) into history
                if db_response_text and bot_msg_to_save:
                    b_media_type, b_file_id = _extract_photo_meta(bot_msg_to_save)
                    await chat_context.add_message(
                        role="model",
                        text=db_response_text.strip(),
                        message_id=bot_msg_to_save.message_id,
                        timestamp=ts_str,
                        media_type=b_media_type,
                        file_id=b_file_id,
                    )

            # Schedule next run or mark completed
            now_utc = datetime.now(timezone.utc)
            if is_recurring and interval_minutes:
                safe_interval = max(int(interval_minutes), 30)
                scheduled_run = task.get("next_run_at")
                if scheduled_run:
                    # Keep fixed anchor time to prevent schedule drift
                    if scheduled_run.tzinfo is None:
                        scheduled_run = scheduled_run.replace(tzinfo=timezone.utc)
                    next_run = scheduled_run
                    while next_run <= now_utc:
                        next_run += timedelta(minutes=safe_interval)
                else:
                    next_run = now_utc + timedelta(minutes=safe_interval)

                await self._db.update_scheduled_task_after_run(
                    task_id=task_id,
                    next_run_at=next_run,
                    is_recurring=True
                )
                logger.info(f"Recurring task {task_id} completed run. Next run at: {next_run.isoformat()}")
            else:
                await self._db.update_scheduled_task_after_run(
                    task_id=task_id,
                    next_run_at=None,
                    is_recurring=False
                )
                logger.info(f"One-time scheduled task {task_id} completed successfully.")

        except Exception as e:
            logger.error(f"Failed to execute scheduled task {task_id}: {e}", exc_info=True)
            await self._db.update_scheduled_task_after_run(
                task_id=task_id,
                next_run_at=None,
                is_recurring=False,
                error=str(e)
            )
