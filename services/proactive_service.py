import logging
import random
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any, Tuple

from google.genai.types import (
    GenerateContentConfig,
    Content,
    Part,
    Tool,
    ToolConfig,
    FunctionCallingConfig,
    AutomaticFunctionCallingConfig,
)
from pydantic import BaseModel, Field

from core.key_manager import get_key_manager
from services.world_memory_service import WorldMemoryService

logger = logging.getLogger(__name__)


class ResearchDecision(BaseModel):
    search_query: str = Field(description="A concise search query to research this topic via web search.")
    topic_label: str = Field(description="A short label (3-6 words) describing the topic for memory storage.")
    reasoning: str = Field(description="Why Mia finds this topic interesting right now.")


class ProactiveMessageDecision(BaseModel):
    should_message: bool = Field(description="Whether Mia actually wants to write to this person/group right now.")
    message: str = Field(default="", description="The message text to send. Empty if should_message is False.")
    reasoning: str = Field(description="Brief reasoning for the decision.")


class ProactiveService:
    """
    Handles all proactive AI behaviors:
    1. Web research — Mia decides what to search, processes results, saves to world memory
    2. Proactive messaging — Mia decides whether and what to write to users/groups
    """

    def __init__(self, db_manager, bot, world_memory_service: WorldMemoryService):
        self._db = db_manager
        self._bot = bot
        self._world_memory = world_memory_service
        self._key_manager = get_key_manager()

    async def _get_settings(self) -> Dict[str, Any]:
        settings = await self._db.get_system_settings()
        return settings.get("proactive", {})

    async def _get_system_instruction(self) -> str:
        settings = await self._db.get_system_settings()
        return settings.get("system_instruction", "You are Mia Zareva.")

    async def _get_model(self) -> str:
        settings = await self._db.get_system_settings()
        return settings.get("gemini_api_model") or "gemini-2.5-flash"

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
            cfg = await self._get_settings()
            recent_topics = await self._world_memory.get_recent_topics(15)
            system_instruction = await self._get_system_instruction()
            model = await self._get_model()
            queued_topics = await self._db.get_all_queued_research_topics()

            result = await self._run_agentic_research(
                system_instruction=system_instruction,
                model=model,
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

    def _get_research_declarations(self, mcp_manager) -> list:
        """Filter MCP declarations to web search / fetch tools (excluding music, media, resource helpers)."""
        excluded = (
            "image", "photo", "reverse_image", "vision", "picture",
            "music", "audio", "sticker", "list_resources", "read_resource", "list_",
        )
        decls = []
        for decl in getattr(mcp_manager, "mcp_declarations", []) or []:
            name = (getattr(decl, "name", "") or "").lower()
            if not name or any(kw in name for kw in excluded):
                continue
            decls.append(decl)
        return decls

    def _parse_research_output(self, raw_text: str) -> Optional[Tuple[str, str, List[str], str]]:
        import json
        import re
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

    async def _run_agentic_research(
        self,
        system_instruction: str,
        model: str,
        recent_topics: List[str],
        seed_topics: str,
        queued_topics: Optional[List[Dict[str, Any]]] = None,
    ) -> Optional[Tuple[str, str, List[str], Optional[Any], List[str]]]:
        """Let the model pick a topic and choose/call MCP web search tools autonomously."""
        from services.ai_service import get_ai_service
        ai_service = get_ai_service()

        await ai_service._sync_settings(self._db)
        await ai_service.mcp_manager.connect()
        research_decls = self._get_research_declarations(ai_service.mcp_manager)
        if not research_decls:
            logger.warning("Proactive research: no MCP web research tools available")
            return None

        try:
            from zoneinfo import ZoneInfo
            odessa_tz = ZoneInfo("Europe/Kyiv")
        except Exception:
            odessa_tz = timezone(timedelta(hours=3))
        time_str = datetime.now(odessa_tz).strftime("%Y-%m-%d %H:%M (%A)")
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

        contents: List[Content] = [Content(role="user", parts=[Part(text=prompt)])]
        tools_arg = [Tool(function_declarations=research_decls)]
        used_tools: List[str] = []
        raw_tool_texts: List[str] = []
        final_text = ""
        max_turns = 6

        for turn in range(1, max_turns + 1):
            is_last_turn = turn == max_turns
            resp = await self._key_manager.generate_content_async(
                model=model,
                contents=contents,
                config=GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=0.7,
                    tools=tools_arg,
                    tool_config=ToolConfig(function_calling_config=FunctionCallingConfig(mode="NONE")) if is_last_turn else None,
                    automatic_function_calling=AutomaticFunctionCallingConfig(disable=True),
                ),
            )

            if not resp.function_calls or is_last_turn:
                final_text = (resp.text or "").strip()
                break

            if resp.candidates and resp.candidates[0].content:
                contents.append(resp.candidates[0].content)

            mcp_calls = [c for c in resp.function_calls if c.name]
            if not mcp_calls:
                final_text = (resp.text or "").strip()
                break

            parts = await ai_service.mcp_manager.process_function_calls(mcp_calls)
            for c, p in zip(mcp_calls, parts):
                resp_obj = getattr(getattr(p, "function_response", None), "response", None)
                if isinstance(resp_obj, dict) and not resp_obj.get("error"):
                    used_tools.append(c.name)
                    res_val = resp_obj.get("result")
                    if res_val:
                        raw_tool_texts.append(str(res_val))
                elif isinstance(resp_obj, str) and resp_obj.strip():
                    used_tools.append(c.name)
                    raw_tool_texts.append(resp_obj)

            contents.append(Content(role="user", parts=parts))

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

    async def _pick_research_topic(self, system_instruction: str, model: str,
                                     recent_topics: List[str], seed_topics: str,
                                     queued_topics: List[Dict[str, Any]] = None) -> Tuple[Optional[ResearchDecision], Optional[Any]]:
        """Ask Mia to pick an interesting topic to research, choosing from her saved curiosity notes or thinking of something new."""
        try:
            from zoneinfo import ZoneInfo
            odessa_tz = ZoneInfo("Europe/Kyiv")
        except Exception:
            odessa_tz = timezone(timedelta(hours=3))
        now = datetime.now(odessa_tz)
        time_str = now.strftime("%Y-%m-%d %H:%M (%A)")

        recent_str = ", ".join(recent_topics) if recent_topics else "Nothing yet — this is your first research!"

        saved_topics_section = ""
        queued_map = {}
        if queued_topics:
            lines = []
            for i, q in enumerate(queued_topics):
                idx = i + 1
                queued_map[idx] = q
                lines.append(f"{idx}. Topic: \"{q.get('topic_label')}\" (Query: \"{q.get('search_query')}\")")
            saved_topics_section = (
                "\n\n--- YOUR SAVED CURIOSITY TOPICS (things you previously decided you wanted to look into) ---\n"
                + "\n".join(lines) + "\n"
                "You can pick one of these saved topics to research, OR you can explore a completely new spontaneous topic if you prefer."
            )

        prompt = (
            f"Current time: {time_str}\n\n"
            f"You recently researched these topics (do NOT repeat them):\n{recent_str}\n"
            f"{saved_topics_section}\n\n"
        )
        if seed_topics:
            prompt += f"Your general interests: {seed_topics}\n\n"

        prompt += (
            "Pick ONE topic you'd genuinely like to research right now. "
            "You can choose one from your saved curiosity topics above, OR pick a completely new spontaneous topic. "
            "Think about what you are most curious about right now.\n\n"
            "Return a search query and a short topic label."
        )

        try:
            response = await self._key_manager.generate_content_async(
                model=model,
                contents=[Content(role="user", parts=[Part(text=prompt)])],
                config=GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=0.9,
                    response_mime_type="application/json",
                    response_schema=ResearchDecision
                )
            )
            decision = None
            if response.parsed:
                decision = response.parsed
            elif response.text:
                import json
                data = json.loads(response.text)
                decision = ResearchDecision(**data)

            if not decision:
                return None, None

            # Check if Mia picked one of the queued topics
            chosen_id = None
            if queued_topics:
                for q in queued_topics:
                    q_label = (q.get("topic_label") or "").lower().strip()
                    d_label = (decision.topic_label or "").lower().strip()
                    q_query = (q.get("search_query") or "").lower().strip()
                    d_query = (decision.search_query or "").lower().strip()
                    if q_label in d_label or d_label in q_label or q_query in d_query or d_query in q_query:
                        chosen_id = q.get("_id")
                        break

            return decision, chosen_id
        except Exception as e:
            logger.error(f"Failed to pick research topic: {e}", exc_info=True)
            return None, None

    async def _execute_web_search(self, query: str) -> Optional[str]:
        """Execute a search via MCP search tools with ordered fallback (Grok -> Exa -> Gemini -> other)."""
        try:
            from google.genai.types import FunctionCall
            from services.ai_service import get_ai_service
            ai_service = get_ai_service()

            # Ensure settings and MCP are synced with DB
            await ai_service._sync_settings(self._db)
            await ai_service.mcp_manager.connect()

            if not ai_service.mcp_manager.adapters_map:
                logger.warning("Proactive research: No MCP adapters available")
                return None

            EXCLUDED_KEYWORDS = (
                "image", "photo", "reverse_image", "vision", "picture",
                "music", "audio", "sticker", "list_resources", "read_resource", "list_",
            )
            candidates: List[str] = []

            def _is_eligible(name: str) -> bool:
                low = name.lower()
                return not any(kw in low for kw in EXCLUDED_KEYWORDS)

            # Build ordered candidate list so failures fall back cleanly across search providers
            for matcher in (
                lambda low: low == "ask_grok",
                lambda low: low == "web_search_exa" or ("search" in low and "exa" in low),
                lambda low: low == "ask_gemini",
                lambda low: "web_search" in low,
                lambda low: any(k in low for k in ("search", "tavily", "brave", "duckduckgo")),
            ):
                for tool_name in list(ai_service.mcp_manager.adapters_map.keys()):
                    if tool_name in candidates or not _is_eligible(tool_name):
                        continue
                    if matcher(tool_name.lower()):
                        candidates.append(tool_name)

            if not candidates:
                logger.warning("Proactive research: No web/text search tool found in MCP adapters")
                return None

            for search_tool_name in candidates:
                search_args: Dict[str, Any] = {}
                low = search_tool_name.lower()
                if "grok" in low or "ask_gemini" in low:
                    search_args["message"] = query
                elif "exa" in low:
                    search_args["query"] = query
                    search_args["numResults"] = 5
                else:
                    search_args["query"] = query

                search_call = FunctionCall(name=search_tool_name, args=search_args)
                # Use mcp_manager.process_function_calls so transport drops trigger reconnect + retry
                parts = await ai_service.mcp_manager.process_function_calls([search_call])
                if not parts:
                    continue

                part = parts[0]
                if hasattr(part, "function_response") and part.function_response:
                    response_data = part.function_response.response
                    if isinstance(response_data, dict):
                        if response_data.get("error"):
                            logger.warning(
                                f"Proactive research: MCP tool '{search_tool_name}' failed: {response_data.get('error')}; trying fallback..."
                            )
                            continue
                        result = response_data.get("result") or ""
                        if isinstance(result, str) and result.strip():
                            return result
                        if isinstance(result, (dict, list)) and result:
                            import json
                            return json.dumps(result, ensure_ascii=False, indent=2)[:8000]
                    elif isinstance(response_data, str) and response_data.strip():
                        return response_data

            return None
        except Exception as e:
            logger.error(f"MCP search failed: {e}", exc_info=True)
            return None

    async def _execute_exa_search(self, query: str) -> Optional[str]:
        return await self._execute_web_search(query)

    async def _summarize_research(self, system_instruction: str, model: str,
                                    topic: str, query: str, raw_results: str) -> Optional[str]:
        """Summarize raw search results into a concise knowledge entry."""
        prompt = (
            f"You just searched the web for: \"{query}\" (topic: {topic})\n\n"
            f"Here are the raw results:\n{raw_results[:6000]}\n\n"
            "Summarize the key findings into a concise paragraph (3-5 sentences). "
            "Focus on interesting facts, current events, or useful information. "
            "Write in the same language as the search results if they're in Russian/Ukrainian, otherwise in Russian. "
            "Do NOT include filler words or meta-commentary — just the facts."
        )
        try:
            response = await self._key_manager.generate_content_async(
                model=model,
                contents=[Content(role="user", parts=[Part(text=prompt)])],
                config=GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=0.4,
                )
            )
            return response.text if response.text else None
        except Exception as e:
            logger.error(f"Failed to summarize research: {e}")
            return None

    def _extract_urls(self, raw_results: str) -> List[str]:
        """Extract URLs from raw search results."""
        import re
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
            cfg = await self._get_settings()
            if not cfg.get("messaging_enabled", True):
                return 0

            system_instruction = await self._get_system_instruction()
            model = await self._get_model()

            # Get world memory snippet for context
            world_memory_text = await self._world_memory.get_memory_for_injection(
                max_chars=cfg.get("world_memory_max_chars", 4000)
            )

            # Process private chats
            users = await self._get_eligible_chats(is_group=False, cfg=cfg)
            for chat_doc in users:
                try:
                    if await self._try_send_proactive(chat_doc, is_group=False,
                                                       system_instruction=system_instruction,
                                                       model=model,
                                                       world_memory_text=world_memory_text, cfg=cfg):
                        sent_count += 1
                        import asyncio
                        await asyncio.sleep(2)  # Avoid Telegram rate limits
                except Exception as e:
                    chat_id = chat_doc.get("telegram_id") or chat_doc.get("telegram_chat_id")
                    logger.error(f"Proactive messaging error for chat {chat_id}: {e}")

            # Process groups
            groups = await self._get_eligible_chats(is_group=True, cfg=cfg)
            for chat_doc in groups:
                try:
                    if await self._try_send_proactive(chat_doc, is_group=True,
                                                       system_instruction=system_instruction,
                                                       model=model,
                                                       world_memory_text=world_memory_text, cfg=cfg):
                        sent_count += 1
                        import asyncio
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

        if is_group:
            collection = self._db.groups
            id_field = "telegram_chat_id"
        else:
            collection = self._db.users
            id_field = "telegram_id"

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

        # Apply probability filter
        probability = cfg.get("messaging_probability", 0.3)
        filtered = [c for c in chats if random.random() < probability]

        logger.info(f"Proactive messaging: {len(chats)} eligible {'groups' if is_group else 'users'}, "
                     f"{len(filtered)} passed probability filter ({probability})")
        return filtered

    async def _try_send_proactive(self, chat_doc: dict, is_group: bool,
                                    system_instruction: str, model: str,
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
        try:
            from zoneinfo import ZoneInfo
            odessa_tz = ZoneInfo("Europe/Kyiv")
        except Exception:
            odessa_tz = timezone(timedelta(hours=3))
        now = datetime.now(odessa_tz)
        time_str = now.strftime("%Y-%m-%d %H:%M (%A)")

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

        # Acquire per-chat generation lock — same lock used by user-message handlers
        # to prevent concurrent AI generation + history writes for the same chat.
        from bot.handlers import _get_generation_lock
        lock = _get_generation_lock(chat_id)
        async with lock:
            try:
                response = await self._key_manager.generate_content_async(
                    model=model,
                    contents=[Content(role="user", parts=[Part(text=prompt)])],
                    config=GenerateContentConfig(
                        system_instruction=system_instruction,
                        temperature=0.8,
                        response_mime_type="application/json",
                        response_schema=ProactiveMessageDecision
                    )
                )

                decision = None
                if response.parsed:
                    decision = response.parsed
                elif response.text:
                    import json
                    data = json.loads(response.text)
                    decision = ProactiveMessageDecision(**data)

                if not decision or not decision.should_message or not decision.message.strip():
                    logger.info(f"Proactive: Mia chose NOT to message {chat_name}"
                               f" (reason: {decision.reasoning if decision else 'no decision'})")
                    return False

                # Send the message
                message_text = decision.message.strip()
                logger.info(f"Proactive: Mia sending message to {chat_name}: {message_text[:100]}...")

                sent_msg = await self._bot.send_message(chat_id=chat_id, text=message_text)

                # Save to history
                from core.database import ChatContext
                doc = chat_doc
                ctx = ChatContext(self._db, chat_id, is_group, doc)
                await ctx.add_message("model", message_text, sent_msg.message_id)

                # Update proactive state
                now_utc = datetime.utcnow()
                proactive_state = chat_doc.get("proactive", {})
                consecutive = proactive_state.get("consecutive_ignored", 0)

                # If previous message was also unanswered, increment
                if proactive_state.get("awaiting_reply", False):
                    consecutive += 1

                await collection.update_one(
                    {id_field: chat_id},
                    {"$set": {
                        "proactive.last_proactive_sent_at": now_utc,
                        "proactive.last_proactive_message_id": sent_msg.message_id,
                        "proactive.awaiting_reply": True,
                        "proactive.consecutive_ignored": consecutive
                    }}
                )

                logger.info(f"Proactive message sent to {chat_name} (msg_id: {sent_msg.message_id})")
                return True

            except Exception as e:
                err_str = str(e)
                # Check for permanent permission/access errors so we don't retry endlessly
                if any(kw in err_str.lower() for kw in [
                    "not enough rights", "forbidden", "blocked", "chat not found",
                    "user is deactivated", "bot was kicked", "have no rights",
                    "need administrator rights"
                ]):
                    logger.warning(
                        f"Proactive: bot has no rights to message {chat_name} (chat_id: {chat_id}): {e}. "
                        "Disabling proactive messaging for this chat."
                    )
                    try:
                        await collection.update_one(
                            {id_field: chat_id},
                            {"$set": {
                                "proactive.disabled": True,
                                "proactive.disabled_reason": err_str,
                                "proactive.awaiting_reply": False,
                                "proactive.consecutive_ignored": 999
                            }}
                        )
                    except Exception as db_err:
                        logger.error(f"Failed to update proactive disabled state for {chat_id}: {db_err}")
                else:
                    logger.error(f"Failed to generate/send proactive message to {chat_name}: {e}", exc_info=True)
                return False
