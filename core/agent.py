"""How Mia comes up with an answer: asks the model, runs the tools it calls, asks again."""
import asyncio
import json
import logging
import re
from typing import Iterable

from core import history
from core.client import Answer
from core.jobs import JobProgress
from core.llm import LLM, Message, Reply, ToolReturn
from core.prompt import system_prompt
from core.tools import Context, Toolbox, Voice, run_tool

logger = logging.getLogger(__name__)

MAX_TURNS = 20
SAY_SECONDS = 20
TEMPERATURE = 0.7
DEFAULT_CHARACTER = "You are Mia Zareva."

ERROR_TEXT = "Ой, у меня что-то сломалось, пока я отвечала( Попробуй ещё раз чуть позже"
EMPTY_TEXT = "Слушай, у меня тут связь с серваком на секунду моргнула — повтори, пожалуйста, что ты писал)"
BLOCKED_TEXT = "Ой, что-то сервер выдал какую-то странную ошибку на твое сообщение... Даже не знаю почему. Попробуй написать чуть иначе? )"
NO_ANSWER_TEXT = "Слушай, я тут слишком глубоко закопалась в поисках и ответ сорвался 😅 Можешь ещё раз кинуть вопрос — сразу отвечу коротко и по делу)"

LAST_TURN = (
    "\n\nCRITICAL SYSTEM NOTICE: Tool call budget reached. Do NOT invoke any tools. "
    "Write your final, helpful response to the user in plain text right now using the facts already gathered."
)
ALMOST_LAST_TURN = "[СИСТЕМА: Следующий шаг — последний. В следующем ответе сразу дай итоговый ответ собеседнику на основе найденных данных.]"
MEDIA_NOTE = "[Запрошенные изображения/медиа загружены выше. Внимательно изучи их визуально и ответь на вопрос собеседника.]"


_LEAKED_THOUGHT_PREFIX_RE = re.compile(
    r"^\s*(?:testing\s*/\s*checking|thinking(?:\s+process)?|self[- ]check|final\s+check|internal\s+check|note\s+to\s+self|reasoning)\s*:",
    re.IGNORECASE,
)
_VOICE_META_SILENCE_RE = re.compile(
    r"(?:leave\s+(?:the\s+)?final\s+text\s+(?:completely\s+)?empty|output\s+nothing|return\s+empty|send\s+(?:only\s+)?audio|without\s+text|только\s+аудио|без\s+текст)",
    re.IGNORECASE,
)


def clean_text(text: str) -> str:
    """Remove wrappings and system marks that models sometimes copy into the answer."""
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text).strip()
    if text.startswith("{") and text.endswith("}"):
        try:
            data = json.loads(text)
            text = data.get("message") or data.get("response") or data.get("text") or text
        except ValueError:
            pass
    text = re.sub(r"\[MsgID:\s*\d+\]\s*", "", text)
    text = re.sub(r"\[\d{1,2}:\d{2}\]\s*", "", text)
    text = re.sub(r"^\[.*?\]:\s*", "", text).strip()
    if _LEAKED_THOUGHT_PREFIX_RE.match(text):
        return ""
    return text


class Agent:
    def __init__(self, llm: LLM, toolbox: Toolbox):
        self.llm = llm
        self.toolbox = toolbox

    async def answer(self, ctx: Context, text: str, media: Iterable = (), current_photos: Iterable = (),
                     background: bool = False) -> Answer:
        """Answer a message. Never raises: when the model is unavailable, `failed` is set.

        In the background nobody waits, so slow tools are allowed too."""
        try:
            return await self._answer(ctx, text, list(media), set(current_photos), background)
        except Exception as e:
            logger.critical(f"Could not answer in chat {ctx.chat.id}: {e}", exc_info=True)
            return Answer(ERROR_TEXT, failed=True)

    async def _answer(self, ctx: Context, text: str, media: list, current_photos: set, background: bool) -> Answer:
        if ctx.job is None:
            ctx.job = JobProgress()
        progress = ctx.job
        progress.max_turns = MAX_TURNS
        try:
            settings = await ctx.db.get_system_settings()
            tools = {n: t for n, t in (await self.toolbox.tools(ctx.client)).items()
                     if (t.connector != "background" if background else t.in_chat)}
            specs = [t.spec for t in tools.values()]
            system = await system_prompt(ctx, settings.get("system_instruction") or DEFAULT_CHARACTER)
            system += "\n\n" + await self.toolbox.prompt(ctx)

            photos = await history.load_photos(ctx.chat.history, ctx.client, current_photos,
                                               limit=_photo_limit(settings))
            past = history.to_messages(ctx.chat.history, photos)
            question = Message("user", ([_with_marks(ctx, text)] if text else []) + media)
            messages = past + [question]

            outbox: list = []
            notes: list = []
            applied_updates: list[str] = []
            last_text = final_text = ""
            for turn in range(1, MAX_TURNS + 1):
                last = turn == MAX_TURNS
                progress.set_turn(turn, MAX_TURNS, "thinking")
                if pending := progress.drain_updates():
                    applied_updates.extend(pending)
                    notice = _format_job_updates(pending)
                    if messages and messages[-1].role == "user":
                        messages[-1] = Message("user", list(messages[-1].parts) + [notice])
                    else:
                        messages.append(Message("user", [notice]))
                if last:
                    # Final turn has tools disabled and no follow-up turns left
                    progress.close_updates()

                reply = await self._ask(messages, system + LAST_TURN if last else system, specs, use_tools=not last)
                if reply.empty and turn == 1:
                    logger.warning("The model returned nothing, asking once more")
                    reply = await self._ask(messages, system, specs)
                    if reply.empty:
                        return Answer(EMPTY_TEXT, failed=True)
                logger.info(f"Turn {turn}: model={reply.model}, text={bool(reply.text)}, tools={[c.name for c in reply.tool_calls]}")

                if reply.blocked:
                    logger.warning(f"The provider refused the request: {reply.blocked}")
                    return Answer(await self._explain_refusal(ctx, system), outbox)
                last_text = reply.text or last_text
                if not reply.tool_calls:
                    if not last and (pending := progress.drain_updates()):
                        applied_updates.extend(pending)
                        notice = _format_job_updates(pending, after_draft=True)
                        if reply.message.parts or reply.message.native:
                            messages.append(reply.message)
                            messages.append(Message("user", [notice]))
                        elif messages and messages[-1].role == "user":
                            messages[-1] = Message("user", list(messages[-1].parts) + [notice])
                        else:
                            messages.append(Message("user", [notice]))
                        last_text = ""
                        continue
                    progress.finish()
                    if outbox and not reply.text:
                        last_text = ""
                    final_text = reply.text if outbox else last_text
                    break
                if last:
                    progress.finish()
                    break

                messages.append(reply.message)
                results: list = []
                seen: list = []
                seen_note = ""
                for call in reply.tool_calls:
                    progress.start_tool(call.name)
                    result = await run_tool(tools, ctx, call.name, call.args)
                    progress.finish_tool()
                    outbox += result.outbox
                    if result.stop:
                        return Answer("", outbox)
                    results.append(ToolReturn(call, result.response))
                    seen += result.media
                    seen_note = seen_note or result.media_note
                    notes.append(f"[{call.name}]: {json.dumps(result.response, ensure_ascii=False, default=str)[:1200]}")
                if turn == MAX_TURNS - 1:
                    results.append(ALMOST_LAST_TURN)
                if pending := progress.drain_updates():
                    applied_updates.extend(pending)
                    results.append(_format_job_updates(pending))
                messages.append(Message("user", results))
                if seen:
                    messages.append(Message("user", seen + [seen_note or MEDIA_NOTE]))

            final_text = final_text if outbox else (final_text or last_text)
            if not final_text and not outbox:
                progress.set_stage("summarizing")
                progress.close_updates()
                final_text = await self._sum_up(past, question, system, notes, applied_updates)
                if not final_text:
                    return Answer(NO_ANSWER_TEXT, failed=True)
            cleaned_final = clean_text(final_text)
            if cleaned_final and any(isinstance(item, Voice) for item in outbox) and _VOICE_META_SILENCE_RE.search(cleaned_final):
                logger.info("Suppressed model meta-commentary after send_voice: %r", cleaned_final[:120])
                cleaned_final = ""
            return Answer(cleaned_final, outbox)
        finally:
            progress.finish()

    async def say(self, ctx: Context, note: str, otherwise: str) -> str:
        """A short message in Mia's words about something that has happened; `otherwise` if the model is unavailable."""
        try:
            settings = await ctx.db.get_system_settings()
            system = await system_prompt(ctx, settings.get("system_instruction") or DEFAULT_CHARACTER)
            messages = history.to_messages(ctx.chat.history[-12:]) + [Message("user", [note])]
            return clean_text((await asyncio.wait_for(self._ask(messages, system, []), SAY_SECONDS)).text) or otherwise
        except Exception as e:
            logger.warning(f"Could not put it into words: {e!r}")
            return otherwise

    async def _ask(self, messages: list, system: str, specs: list, use_tools: bool = True) -> Reply:
        return await self.llm.generate(messages, system=system, tools=specs, use_tools=use_tools, temperature=TEMPERATURE)

    async def _sum_up(self, past: list, question: Message, system: str, notes: list,
                      applied_updates: list[str] = ()) -> str:
        """The model used its tools but wrote nothing: ask for the answer without tools."""
        logger.warning("No text after the tool calls, asking for a summary")
        found = "\n\n".join(notes[-20:])[:8000] or "(нет дополнительных данных от инструментов)"
        updates_section = ""
        if applied_updates:
            lines = "\n".join(f"- {u}" for u in applied_updates)
            updates_section = f"\n\nДополнительные уточнения от собеседника:\n{lines}"
        request = (
            "[СИСТЕМА: Поиск завершён. Ниже — собранные тобой результаты инструментов. "
            "На их основе и истории диалога прямо сейчас дай собеседнику живой, понятный и полезный ответ в своём стиле (Мии). "
            "Если каких-то точных ссылок не нашлось, честно скажи те варианты/сайты, которые точно нашлись или объясни проблему.]\n\n"
            f"Собранные данные:\n{found}{updates_section}"
        )
        try:
            return (await self._ask(past + [Message("user", question.parts + [request])], system, [])).text
        except Exception as e:
            logger.error(f"The summary failed too: {e}")
            return ""

    async def _explain_refusal(self, ctx: Context, system: str) -> str:
        """Replace the message that the provider refused, so that it does not block the chat forever."""
        if ctx.message_id is None:
            return BLOCKED_TEXT
        name = (ctx.sender.first_name if ctx.sender else "") or "User"
        stub = {
            "role": "user", "message_id": ctx.message_id, "timestamp": ctx.timestamp,
            "text": f"*(Сообщение от {name} было удалено фильтром безопасности сервера из-за недопустимого содержимого)*",
        }
        try:
            cleaned = [{k: v for k, v in m.items() if k != "pending"}
                       for m in ctx.chat.history if m.get("message_id") != ctx.message_id] + [stub]
            await ctx.chat.replace_history(cleaned)
            reply = await self._ask(history.to_messages(cleaned), system + (
                "\n\nCRITICAL SYSTEM EVENT: The user's last message caused the server to return an error/policy block. "
                "Respond to the user naturally in your own words. Tell them that the servers returned an unexpected error "
                "and you don't know why, or ask them to rephrase without mentioning internal policies."
            ), [])
            return clean_text(reply.text) or BLOCKED_TEXT
        except Exception as e:
            logger.error(f"Could not explain the refusal: {e}", exc_info=True)
            return BLOCKED_TEXT


def _photo_limit(settings: dict) -> int:
    try:
        return max(0, min(10, int(settings.get("recent_context_photos", 4))))
    except (TypeError, ValueError):
        return 4


def _with_marks(ctx: Context, text: str) -> str:
    if text.lstrip().startswith("[MsgID:"):
        return text
    marks = [f"[MsgID: {ctx.message_id}]" if ctx.message_id else "", f"[{ctx.timestamp}]" if ctx.timestamp else ""]
    return " ".join([m for m in marks if m] + [text])


def _format_job_updates(updates: list[str], after_draft: bool = False) -> str:
    lines = "\n".join(f"- {u}" for u in updates)
    if after_draft:
        return (
            "[СИСТЕМА: Пока ты готовила этот ответ, собеседник добавил новое уточнение к фоновой задаче:\n"
            f"{lines}\n"
            "Не отправляй старый черновик как есть — учти уточнение (при необходимости вызови нужные инструменты) "
            "и дай обновлённый итоговый ответ.]"
        )
    return (
        "[СИСТЕМА: Новое уточнение от собеседника к выполняемой фоновой задаче:\n"
        f"{lines}\n"
        "Обязательно учти это уточнение в дальнейшей работе и итоговом ответе.]"
    )

