"""The light model's jobs: deciding whether Mia should answer in a group, summaries, checking facts."""
import logging
import re
from typing import Optional

from pydantic import BaseModel, Field

from core.llm import LIGHT, LLM, Message, ToolReturn, parse_json
from core.tools import Context, Toolbox, run_tool

logger = logging.getLogger(__name__)

NAMES = ("мия", "мие", "мию", "мией", "миею", "міє", "мія", "мію", "мією", "миа", "mia")
MAX_LOOKUPS = 3

SYSTEM = (
    "You are the Gatekeeper for a chat persona named Mia. "
    "Your job is to read the latest message and the chat history, and decide if Mia should respond.\n\n"
    "Rules:\n"
    "1. Output 'RESPOND' if the message is directed at Mia, asks a question, or requires her input.\n"
    "2. Output 'IGNORE' if the message is casual chatter between other group members, meaningless noise, or explicitly doesn't require a response."
)


class Decision(BaseModel):
    reasoning: str = Field(description="Brief explanation of why this action was chosen.")
    respond: bool = Field(description="True if Mia should respond to this message, false to ignore it.")


class EpochSummary(BaseModel):
    topics: list[str] = Field(description="3-7 key topics discussed during this epoch, as short noun phrases.")
    participants: list[str] = Field(description="Names of people who participated in this conversation epoch.")
    summary: str = Field(description="Concise summary of the conversation epoch. Keep only the most important context, facts, names, events, and emotional moments. Max 500 words.")


class FactCheck(BaseModel):
    has_contradiction: bool = Field(description="True if the new fact directly contradicts an existing fact about the same topic.")
    contradicted_fact: str = Field(default="", description="The exact text of the contradicted existing fact, or empty if no contradiction.")
    reasoning: str = Field(default="", description="Brief explanation of the contradiction check result.")


def mentions_mia(text: str, handle: str = "") -> bool:
    text = (text or "").lower()
    return any(re.search(rf"\b{n}\b", text) for n in NAMES) or bool(handle and handle.lower() in text)


class Gatekeeper:
    def __init__(self, llm: LLM, toolbox: Toolbox):
        self._llm = llm
        self._toolbox = toolbox

    async def wants_answer(self, ctx: Context, text: str) -> bool:
        """Should Mia answer in this group? When the model is unavailable, only if she was named."""
        try:
            decision = await self._decide(ctx, text)
        except Exception as e:
            logger.critical(f"The gatekeeper is unavailable: {e}")
            decision = None
        if decision is None:
            return mentions_mia(text, getattr(ctx.client, "handle", ""))
        logger.info(f"Gatekeeper: {'respond' if decision.respond else 'ignore'} ({decision.reasoning})")
        return decision.respond

    async def _decide(self, ctx: Context, text: str) -> Optional[Decision]:
        tools = {n: t for n, t in (await self._toolbox.tools(ctx.client)).items() if t.read_only}
        handle = getattr(ctx.client, "handle", "")
        recent = "".join(
            f"{m.get('role', 'unknown')}: " + (f"[{m['timestamp']}] " if m.get("timestamp") else "") + f"{m.get('text', '')}\n"
            for m in ctx.chat.history[-12:])
        messages = [Message("user", [(
            f"Chat History:\n{recent}\n\n"
            "ENVIRONMENT: GROUP CHAT (Multiple users).\n"
            "STRICT RULES FOR GROUP CHATS:\n"
            f"1. Output 'RESPOND' if the message is CLEARLY addressed to Mia ('Миа', 'Мія', 'Mia'{f', {handle!r}' if handle else ''}, direct reply to Mia's message, direct question to her), OR if Mia literally just asked the user a question in her previous message and the user is answering/continuing that specific 1-on-1 dialogue with her.\n"
            "2. NEVER INTRUDE: If a user is speaking to or addressing ANOTHER person (by name like 'Ярослав, ...', 'Саша, ...', or by mention like '@username'), you MUST output 'IGNORE'! Even if they mention Mia in the 3rd person (e.g. 'Ярослав, скажи ей...', 'переименуй её...'), output 'IGNORE' because the conversation is between those two users.\n"
            "3. If users are chatting with each other, sharing memes, or making general group statements ('всем привет', 'кто в курсе...'), output 'IGNORE'.\n"
            "4. When in doubt in a group chat, PREFER 'IGNORE' to keep Mia unobtrusive, natural, and respectful of the group conversation.\n\n"
            f"If you are unsure whether they are referencing something you talked about recently, you may use the tools ({', '.join(tools)}) to check permanent memory before making your decision.\n\n"
            f"New Message: {text}"
        )])]

        reply, looked_up = None, False
        for _ in range(MAX_LOOKUPS):
            reply = await self._llm.generate(messages, role=LIGHT, system=SYSTEM, temperature=0.1,
                                             tools=[t.spec for t in tools.values()])
            if not reply.tool_calls:
                break
            looked_up = True
            messages += [reply.message, Message("user", [
                ToolReturn(c, (await run_tool(tools, ctx, c.name, c.args)).response) for c in reply.tool_calls])]

        words = set(re.findall(r"RESPOND|IGNORE", (reply.text or "").upper()))
        if not looked_up and len(words) == 1:
            return Decision(reasoning="plain answer", respond=words == {"RESPOND"})
        # After lookups, or when the answer is not clear, ask for it in a fixed form
        reply = await self._llm.generate(messages, role=LIGHT, system=SYSTEM, temperature=0.1, schema=Decision)
        return parse_json(reply.text, Decision)

    async def summarize_text(self, text: str) -> Optional[str]:
        """A short version of a text, or None if the model failed."""
        try:
            return await self._llm.ask(
                "Summarize the following text. "
                "Keep only the most important context, facts, names, and key topics discussed. "
                "Remove all filler words, pleasantries, and 'water'. Make it extremely concise.\n\n"
                f"Text:\n{text}", role=LIGHT, temperature=0.3) or None
        except Exception as e:
            logger.error(f"Could not summarize a text: {e}")
            return None

    async def merge_epochs(self, texts: list) -> str:
        combined = "\n\n---\n\n".join(texts)
        return await self.summarize_text(combined) or combined

    async def summarize_epoch(self, messages: list) -> Optional[EpochSummary]:
        conversation = "".join(
            f"[{m.get('timestamp', '')}] {m.get('role', 'unknown')}: {m['text']}\n" for m in messages if m.get("text"))
        try:
            summary = await self._llm.ask_json(EpochSummary, (
                "Analyze and summarize the following conversation history.\n\n"
                "You must identify:\n"
                "1. The key topics discussed (3-7 short noun phrases)\n"
                "2. The names of all participants (extract from [Name]: prefixes or mentions)\n"
                "3. A concise but informative summary (max 500 words) that preserves:\n"
                "   - Important facts and decisions\n"
                "   - Emotional moments and relationship dynamics\n"
                "   - Key events and their outcomes\n"
                "   - Any promises, plans, or commitments made\n\n"
                "Remove all filler, pleasantries, and repetitive exchanges.\n\n"
                f"Conversation:\n{conversation}"), role=LIGHT, temperature=0.3)
            if summary:
                return summary
        except Exception as e:
            logger.error(f"Could not summarize an epoch: {e}")
        plain = await self.summarize_text(conversation)
        return EpochSummary(topics=[], participants=[], summary=plain) if plain else None

    async def check_fact(self, known: list, new_fact: str) -> Optional[FactCheck]:
        """Does a new fact about a person contradict what is known?"""
        facts = "\n".join(f"{i}. {f.get('fact', '')}" for i, f in enumerate(known, 1))
        return await self._llm.ask_json(FactCheck, (
            "You are checking whether a NEW fact about a user contradicts any of their EXISTING facts.\n\n"
            f"Existing facts:\n{facts}\n\nNew fact: {new_fact}\n\n"
            "Rules:\n"
            "- Only mark as contradiction if the new fact DIRECTLY contradicts a specific existing fact about the SAME topic.\n"
            "- Example contradiction: 'hates coffee' contradicts 'loves coffee'\n"
            "- NOT a contradiction: 'likes tea' does not contradict 'likes coffee' (different topics)\n"
            "- An UPDATE counts as a contradiction: 'moved to Berlin' contradicts 'lives in Odessa'.\n"
            "- If contradicted, return the EXACT text of the contradicted fact.\n"
            "- Be conservative — when in doubt, mark has_contradiction as false."), role=LIGHT, temperature=0.1)
