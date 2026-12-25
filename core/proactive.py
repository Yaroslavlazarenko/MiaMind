"""Mia's own initiative: she looks things up for herself and sometimes writes first."""
import asyncio
import json
import logging
import random
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel, Field

from core import clock
from core.agent import DEFAULT_CHARACTER
from core.client import Answer, NotAllowed
from core.llm import Message, ToolReturn
from core.tools import run_tool
from core.world_memory import WorldMemory

logger = logging.getLogger(__name__)

RESEARCH_TURNS = 6


class ProactiveMessageDecision(BaseModel):
    should_message: bool = Field(description="Whether Mia actually wants to write to this person/group right now.")
    message: str = Field(default="", description="The message text to send. Empty if should_message is False.")
    reasoning: str = Field(description="Brief reasoning for the decision.")


class Proactive:
    def __init__(self, mia: Any, world_memory: WorldMemory, diary: Any = None):
        self._mia = mia
        self._db = mia.db
        self._world_memory = world_memory
        self._diary = diary

    async def _settings(self) -> tuple:
        """(proactive settings, Mia's character)"""
        settings = await self._db.get_system_settings()
        return settings.get("proactive", {}), settings.get("system_instruction") or DEFAULT_CHARACTER

    # =====================================================================
    # RESEARCH
    # =====================================================================

    async def do_research_cycle(self) -> bool:
        """
        Execute one agentic research cycle:
        Mia picks a topic, chooses whichever search/web MCP tool(s) she prefers,
        and summarizes her findings into world memory.
        """
        try:
            cfg, character = await self._settings()
            recent_topics = await self._world_memory.get_recent_topics(15)
            queued_topics = await self._db.get_all_queued_research_topics()

            result = await self._research(
                character=character,
                recent_topics=recent_topics,
                seed_topics=cfg.get("research_topics_seed", ""),
                queued_topics=queued_topics,
            )
            if not result:
                return False

            topic_label, digest, source_urls, chosen_queued_id, used_tools = result
            await self._world_memory.add_entry(
                topic=topic_label,
                content=digest,
                source_urls=source_urls,
                entry_type="research",
            )

            if chosen_queued_id:
                await self._db.delete_queued_research_topic(chosen_queued_id)
                logger.info(f"Proactive research: removed completed topic {chosen_queued_id} from queue.")

            logger.info(
                f"Proactive research complete: '{topic_label}' ({len(digest)} chars, tools={used_tools})"
            )
            return True

        except Exception as e:
            logger.error(f"Proactive research cycle failed: {e}", exc_info=True)
            return False

    def _parse_research_output(self, raw_text: str) -> Optional[Tuple[str, str, List[str], str]]:
        text = (raw_text or "").strip()
        if not text:
            return None
        clean = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
        # Try JSON object extraction even if wrapped in prose
        m = re.search(r"\{[\s\S]*\}", clean)
        if m:
            try:
                data = json.loads(m.group(0))
                if isinstance(data, dict) and data.get("digest"):
                    topic = str(data.get("topic_label") or "Interesting findings").strip()
                    digest = str(data.get("digest") or "").strip()
                    urls = [str(u).strip() for u in (data.get("source_urls") or []) if str(u).strip()]
                    matched = str(data.get("matched_saved_topic") or "").strip()
                    return topic, digest, urls, matched
            except Exception:
                pass
        # Fallback: treat raw text as digest
        first_line = clean.splitlines()[0].strip("#* ").strip()
        topic = first_line[:60] if len(first_line) <= 60 else " ".join(first_line.split()[:6])
        return topic or "Web research", clean, self._extract_urls(clean), ""

    async def _research(
        self,
        character: str,
        recent_topics: List[str],
        seed_topics: str,
        queued_topics: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Tuple[str, str, List[str], Optional[Any], List[str]]]:
        """Let the model pick a topic and read about it with the web tools of the connectors."""
        tools = {n: t for n, t in (await self._mia.toolbox.tools()).items() if t.web}
        if not tools:
            logger.warning("Proactive research: no connector offers web search")
            return None

        time_str = clock.now().strftime("%Y-%m-%d %H:%M (%A)")
        recent_str = ", ".join(recent_topics) if recent_topics else "Nothing yet — this is your first research!"

        saved_topics_section = ""
        if queued_topics:
            lines = [
                f"{i}. Topic: \"{q.get('topic_label')}\" (Query hint: \"{q.get('search_query')}\")"
                for i, q in enumerate(queued_topics, 1)
            ]
            saved_topics_section = (
                "\n\n--- YOUR SAVED CURIOSITY TOPICS ---\n"
                + "\n".join(lines)
                + "\nYou can pick one of these saved topics, OR explore a new spontaneous topic."
            )

        prompt = (
            f"Current time: {time_str}\n\n"
            f"You recently researched these topics (do NOT repeat them):\n{recent_str}\n"
            f"{saved_topics_section}\n\n"
        )
        if seed_topics:
            prompt += f"Your general interests: {seed_topics}\n\n"

        prompt += (
            "Pick ONE topic you are genuinely curious about right now, choose whichever web search / fetch tool(s) "
            "you find best suited for it, actually search for real up-to-date facts (if one tool fails or lacks details, "
            "you may try another), and then return ONLY a JSON object with:\n"
            '{"topic_label": "3-6 words label", "digest": "concise factual paragraph (3-5 sentences, in the language of the results if Russian/Ukrainian, else Russian, no filler)", '
            '"matched_saved_topic": "exact saved topic_label if you chose one from saved topics, else empty string", '
            '"source_urls": ["https://..."]}'
        )

        ctx = self._mia.context(None, None)
        messages = [Message("user", [prompt])]
        used_tools: List[str] = []
        raw_tool_texts: List[str] = []
        final_text = ""
        for turn in range(1, RESEARCH_TURNS + 1):
            last = turn == RESEARCH_TURNS
            reply = await self._mia.llm.generate(messages, system=character, temperature=0.7,
                                                 tools=[t.spec for t in tools.values()], use_tools=not last)
            final_text = reply.text.strip()
            if last or not reply.tool_calls:
                break
            results = []
            for call in reply.tool_calls:
                response = (await run_tool(tools, ctx, call.name, call.args)).response
                results.append(ToolReturn(call, response))
                if not response.get("error"):
                    used_tools.append(call.name)
                    raw_tool_texts.append(str(response.get("result") or ""))
            messages += [reply.message, Message("user", results)]

        if not used_tools:
            logger.warning("Proactive research: agent did not complete any successful search tool call")
            return None

        parsed = self._parse_research_output(final_text)
        if not parsed or not parsed[1]:
            logger.warning("Proactive research: agent returned empty digest")
            return None

        topic_label, digest, json_urls, matched_saved = parsed

        # Merge URLs from agent JSON + raw tool outputs (deduped)
        all_urls: List[str] = []
        seen = set()
        for u in json_urls + self._extract_urls("\n".join(raw_tool_texts)):
            if u and u not in seen:
                seen.add(u)
                all_urls.append(u)
            if len(all_urls) >= 10:
                break

        chosen_id = None
        if queued_topics:
            d_label = (matched_saved or topic_label).lower().strip()
            for q in queued_topics:
                q_label = (q.get("topic_label") or "").lower().strip()
                if q_label and (q_label in d_label or d_label in q_label):
                    chosen_id = q.get("_id")
                    break

        return topic_label, digest, all_urls, chosen_id, used_tools

    def _extract_urls(self, raw_results: str) -> List[str]:
        """Extract URLs from raw search results."""
        urls = re.findall(r'https?://[^\s\'"<>]+', raw_results)
        return urls[:10]  # Cap at 10

    # =====================================================================
    # PROACTIVE MESSAGING
    # =====================================================================

    async def do_messaging_cycle(self) -> int:
        """
        Check all chats (users + groups) and decide whether to message them.
        Returns the number of messages sent.
        """
        sent_count = 0
        try:
            cfg, character = await self._settings()
            if not cfg.get("messaging_enabled", True):
                return 0

            # Get world memory snippet for context
            world_memory_text = await self._world_memory.get_memory_for_injection(
                max_chars=cfg.get("world_memory_max_chars", 4000)
            )

            # Process private chats
            users = await self._get_eligible_chats(is_group=False, cfg=cfg)
            for chat_doc in users:
                try:
                    if await self._try_send_proactive(chat_doc, is_group=False,
                                                       character=character,
                                                       world_memory_text=world_memory_text, cfg=cfg):
                        sent_count += 1
                        await asyncio.sleep(2)  # Avoid Telegram rate limits
                except Exception as e:
                    chat_id = chat_doc.get("telegram_id") or chat_doc.get("telegram_chat_id")
                    logger.error(f"Proactive messaging error for chat {chat_id}: {e}")

            # Process groups
            groups = await self._get_eligible_chats(is_group=True, cfg=cfg)
            for chat_doc in groups:
                try:
                    if await self._try_send_proactive(chat_doc, is_group=True,
                                                       character=character,
                                                       world_memory_text=world_memory_text, cfg=cfg):
                        sent_count += 1
                        await asyncio.sleep(2)
                except Exception as e:
                    chat_id = chat_doc.get("telegram_chat_id")
                    logger.error(f"Proactive messaging error for group {chat_id}: {e}")

            logger.info(f"Proactive messaging cycle complete: {sent_count} messages sent")
            return sent_count

        except Exception as e:
            logger.error(f"Proactive messaging cycle failed: {e}", exc_info=True)
            return sent_count

    async def _get_eligible_chats(self, is_group: bool, cfg: dict) -> List[Dict[str, Any]]:
        """Get all chats that pass the basic eligibility filter."""
        min_silence_hours = cfg.get("messaging_min_silence_hours", 12)
        max_silence_days = cfg.get("messaging_max_silence_days", 14)
        max_ignored = cfg.get("messaging_max_consecutive_ignored", 2)

        cutoff = datetime.utcnow() - timedelta(hours=min_silence_hours)
        too_old_cutoff = datetime.utcnow() - timedelta(days=max_silence_days)

        collection = self._db.groups if is_group else self._db.users

        # Find chats where:
        # 1. Has history (we know who they are)
        # 2. Not globally disabled or proactively disabled
        # 3. Not already awaiting a reply
        # 4. Haven't exceeded max consecutive ignored
        # 5. Last user activity was long enough ago (silence period) but not completely stale/dead
        chats = await collection.find({
            "history": {"$exists": True, "$ne": []},
            "is_active": {"$ne": False},
            "settings.is_global_disabled": {"$ne": True},
            "proactive.disabled": {"$ne": True},
            "proactive.awaiting_reply": {"$ne": True},
            "proactive.consecutive_ignored": {"$not": {"$gte": max_ignored}},
            "proactive.last_user_message_at": {
                "$gte": too_old_cutoff,
                "$lte": cutoff
            }
        }).to_list(None)

        if not is_group:
            chats = [c for c in chats if await self._is_main_account(c)]

        # Apply probability filter
        probability = cfg.get("messaging_probability", 0.3)
        filtered = [c for c in chats if random.random() < probability]

        logger.info(f"Proactive messaging: {len(chats)} eligible {'groups' if is_group else 'users'}, "
                     f"{len(filtered)} passed probability filter ({probability})")
        return filtered

    async def _is_main_account(self, user: dict) -> bool:
        """Of several accounts of one person, only the one used last gets a message."""
        used = user["proactive"]["last_user_message_at"]
        others = (await self._db.accounts_of(user["telegram_id"]))[1:]
        return not others or not await self._db.users.find_one(
            {"telegram_id": {"$in": others}, "proactive.last_user_message_at": {"$gt": used}}, {"_id": 1})

    async def _try_send_proactive(self, chat_doc: dict, is_group: bool,
                                    character: str,
                                    world_memory_text: str, cfg: dict) -> bool:
        """Try to generate and send a proactive message to one chat. Returns True if sent."""
        if is_group:
            chat_id = chat_doc.get("telegram_chat_id")
            chat_name = chat_doc.get("name", "Unknown Group")
            id_field = "telegram_chat_id"
            collection = self._db.groups
        else:
            chat_id = chat_doc.get("telegram_id")
            first = chat_doc.get("first_name", "")
            last = chat_doc.get("last_name", "")
            chat_name = f"{first} {last}".strip() or "Unknown User"
            id_field = "telegram_id"
            collection = self._db.users

        # Get recent history (last 10 messages for context)
        history = chat_doc.get("history", [])[-10:]
        if not history:
            return False

        history_text = ""
        for msg in history:
            role = msg.get("role", "unknown")
            text = msg.get("text", "")
            ts = msg.get("timestamp") or ""
            history_text += f"[{ts}] {role}: {text}\n" if ts else f"{role}: {text}\n"

        # Calculate time since last interaction
        last_user_time = chat_doc.get("proactive", {}).get("last_user_message_at")
        silence_note = ""
        if last_user_time:
            hours_ago = (datetime.utcnow() - last_user_time).total_seconds() / 3600.0
            if hours_ago >= 24:
                silence_note = f"Time since last user interaction: {hours_ago / 24:.1f} days ago."
            else:
                silence_note = f"Time since last user interaction: {hours_ago:.1f} hours ago."

        # Get user facts for private chats
        facts_text = ""
        if not is_group:
            try:
                facts = await self._db.get_user_facts(chat_id, chat_id)
                if facts:
                    facts_text = "\n".join([f"- {f['fact']}" for f in facts])
            except Exception:
                pass

        # Build the prompt for Mia
        time_str = clock.now().strftime("%Y-%m-%d %H:%M (%A)")

        chat_type = "group chat" if is_group else "private chat"
        prompt = (
            f"Current time: {time_str}\n\n"
            f"You are thinking about whether to proactively write to someone.\n"
            f"Chat type: {chat_type}\n"
            f"Chat name: {chat_name}\n\n"
        )

        if facts_text:
            prompt += f"Known facts about this person:\n{facts_text}\n\n"

        if silence_note:
            prompt += f"Context: {silence_note}\n\n"

        prompt += f"Recent conversation history:\n{history_text}\n\n"

        if world_memory_text:
            prompt += (
                f"Your recent world knowledge (things you've learned from research):\n"
                f"{world_memory_text[:3000]}\n\n"
            )

        if self._diary and (own_life := await self._diary.read()):
            prompt += f"Your own life lately (your diary; whatever you tell about yourself has to fit it):\n{own_life}\n\n"

        prompt += (
            "Based on the conversation history and your world knowledge, decide whether to write something.\n"
            "Rules for writing:\n"
            "- If the conversation was recent (1-2 days ago): you can casually follow up on topics or thoughts you were discussing.\n"
            "- If it has been a week or more (5-14 days): the user likely forgot old small-talk details or may have cleared chat. DO NOT reference old random jokes or awkward remarks! Instead, restart the conversation naturally (e.g. ask how they've been doing lately, share an interesting thought/discovery, or just say a friendly hi).\n"
            "- Make it feel natural and unforced. Never interrogate or act like an alarm clock.\n\n"
            "Reasons NOT to write:\n"
            "- The conversation ended naturally and there's nothing genuine to say\n"
            "- It would feel forced, awkward, or spammy\n\n"
        )

        if is_group:
            prompt += (
                "IMPORTANT: For group chats, only write if you have something truly relevant "
                "to the group's recent discussion or if you found interesting info related to it. "
                "Do NOT write just to say hi or ask generic questions in groups.\n\n"
            )

        prompt += (
            "If you decide to write, make it natural and conversational — "
            "as if you just thought of something and decided to share. "
            "Don't be formal, don't start with greetings like 'hey' unless it fits naturally."
        )

        client = self._mia.client_for(chat_id)
        if not client:
            return False
        # The same lock as for answers: never think about one chat twice at the same time
        async with self._mia.lock(chat_id):
            try:
                decision = await self._mia.llm.ask_json(ProactiveMessageDecision, prompt, system=character, temperature=0.8)
                if not decision or not decision.should_message or not decision.message.strip():
                    logger.info(f"Proactive: Mia chose NOT to message {chat_name}"
                                f" (reason: {decision.reasoning if decision else 'no decision'})")
                    return False

                chat = await self._db.get_chat_context(chat_id)
                logger.info(f"Proactive: Mia is writing to {chat_name}")
                if not await self._mia.send(client, chat, Answer(decision.message.strip())):
                    return False

                state = chat_doc.get("proactive", {})
                ignored = state.get("consecutive_ignored", 0) + (1 if state.get("awaiting_reply") else 0)
                await collection.update_one({id_field: chat_id}, {"$set": {
                    "proactive.last_proactive_sent_at": datetime.utcnow(),
                    "proactive.last_proactive_message_id": chat.history[-1]["message_id"],
                    "proactive.awaiting_reply": True,
                    "proactive.consecutive_ignored": ignored,
                }})
                return True
            except NotAllowed as e:
                logger.warning(f"Proactive: not allowed to write to {chat_name}: {e}. Not trying again")
                await collection.update_one({id_field: chat_id}, {"$set": {
                    "proactive.disabled": True,
                    "proactive.disabled_reason": str(e),
                    "proactive.awaiting_reply": False,
                    "proactive.consecutive_ignored": 999,
                }})
            except Exception as e:
                logger.error(f"Proactive: could not write to {chat_name}: {e}", exc_info=True)
            return False
