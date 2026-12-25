"""What Mia remembers about people: short facts, and longer notes about a chat."""
import calendar
import logging
import re
from datetime import datetime
from typing import Optional

from core.tools import Connector, Context, UserId, tool

logger = logging.getLogger(__name__)

STALE_DAYS = 90
STALE_TEMPORARY_DAYS = 30

RULES = """--- MEMORY & CHARACTER PROFILE (CRITICAL) ---
- UNDERSTANDING THE PERSON: Continuously observe and maintain an accurate understanding of the user's personality and character. When you notice key traits (e.g. how they handle stress, their sense of humor, communication preferences, emotional triggers, introversion/extroversion, sensitivity to criticism), record or update this as `category='character'` via `save_user_fact`. Keep character insights concise, clear, and durable so they remain directly visible in your permanent facts! (Do NOT bury important personality traits solely in save_memory notes).
- Proactively use `save_user_fact(user_id, fact, category, expires_at)` to memorize facts. For permanent facts (name, family, background, chronic conditions, character profile), leave expires_at empty. For temporary tasks, active hobbies/crafts, errands, or items they are looking to buy, ALWAYS specify `expires_at` date in 'YYYY-MM-DD' format (e.g. 2-8 weeks into the future).
- If a temporary or ongoing fact naturally relates to what the user is currently discussing, you may casually check on its status (e.g. "Кстати, а ты тот посох доделала?)"). NEVER ask about old errands out of the blue if the topic is completely unrelated.
- If the user confirms the task/project is still ongoing, call `confirm_user_fact(user_id, fact, expires_at)` to refresh it and optionally extend its expiration date.
- If the user says it is finished, bought, or no longer relevant, call `delete_user_fact(user_id, fact)` to remove it from memory, or save an updated completed fact.
- Use `save_memory(topic, content)` to write detailed observations, behavioral patterns, ongoing projects, or relationship dynamics that don't fit into a single fact — think of it as your personal diary about this person. Use `recall_memory(topic)` to read your notes when you see a relevant topic in your PERSONAL NOTES section."""


def nearest_date(text: str) -> str:
    """The closest real date: 2026-02-30 becomes 2026-02-28; today if it is no date at all."""
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", text.strip())
    if not m:
        return datetime.utcnow().strftime("%Y-%m-%d")
    year, month = max(2020, min(2100, int(m[1]))), max(1, min(12, int(m[2])))
    day = max(1, min(calendar.monthrange(year, month)[1], int(m[3])))
    return f"{year:04d}-{month:02d}-{day:02d}"


def check_date(text: str) -> Optional[str]:
    """The date if it is valid, None if there is none; otherwise an error that helps the model."""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError:
        raise ValueError(f"Date '{text}' is invalid or does not exist. Nearest valid date is '{nearest_date(text)}'.")


def _seen(fact: dict) -> Optional[datetime]:
    return fact.get("last_confirmed") or fact.get("date")


def _fact_line(fact: dict, tags: bool = True) -> str:
    seen = _seen(fact)
    line = f"- {seen:%Y-%m-%d}" if seen else "- ?"
    if tags:
        age = (datetime.utcnow() - seen.replace(tzinfo=None)).days if seen else 9999
        category, expires = fact.get("category") or "", fact.get("expires_at")
        if category and category != "other":
            line += f" [{category.upper()}]"
        if expires:
            line += f" [EXP: {expires}]"
        if age > (STALE_TEMPORARY_DAYS if expires else STALE_DAYS):
            line += " [POSSIBLY STALE / NEEDS CHECK]"
    return f"{line}: {fact.get('fact') or ''} (Source: {fact.get('source') or '?'})"


class Memory(Connector):
    name = "memory"

    def __init__(self, gatekeeper):
        super().__init__()
        self._gatekeeper = gatekeeper

    async def prompt(self, ctx: Context) -> str:
        parts = [RULES]
        if ctx.sender:
            try:
                facts = await ctx.db.get_user_facts(ctx.sender.id, ctx.chat.id, also=ctx.nearby)
                known = "\n".join(_fact_line(f) for f in facts) or "No known facts yet."
            except Exception as e:
                logger.error(f"Could not load facts: {e}")
                known = "Error loading facts."
            parts.append(f"Known permanent facts about this user (ID {ctx.sender.id}):\n{known}")
        topics = await ctx.db.get_auto_memory_topics(ctx.chat.id, also=ctx.nearby)
        if topics:
            lines = [f"- **{t.get('topic', '')}**" + (f": {t['preview']}" if t.get("preview") else "") for t in topics]
            parts.append(
                "--- YOUR PERSONAL NOTES & PSYCHOLOGICAL OBSERVATIONS (auto_memory) ---\n"
                "These are your personal notes and observations about this person/chat. You already see the summary of each note below! "
                "If you need full details or historical context on a specific topic, call `recall_memory(topic)`. "
                "To record a new detailed observation, behavioral pattern, or psychological insight, call `save_memory(topic, content)`.\n"
                + "\n".join(lines) + "\n---")
        return "\n\n".join(parts)

    @tool
    async def save_user_fact(self, ctx: Context, user_id: UserId, fact: str, is_global: bool = False,
                             category: str = "other", confirmed: bool = False, expires_at: str = "") -> dict:
        """Save an important fact about a user into your memory.
        Args:
            user_id: The exact ID of the user. You can find this in the [INTERLOCUTOR INFO] section.
            fact: A concise, clear sentence describing what you learned about the user.
            is_global: Set to True ONLY IF this is a completely harmless, public fact (e.g. 'likes pizza') that is safe to bring up in public group chats. Set to False if this is a personal secret, private context, or sensitive info.
            category: The category of this fact. Valid values: 'character' (personality traits, communication style, temperament, humor, sensitivities, emotional habits), 'preference' (likes/dislikes, tastes), 'personal' (age, name, appearance, health), 'work' (job, studies, projects), 'relationship' (family, friends, romantic), 'other' (anything else).
            confirmed: Set to True ONLY when you are re-saving a fact after the user has confirmed it resolves a previously detected contradiction. This skips the contradiction check.
            expires_at: Optional expiration date in YYYY-MM-DD format for temporary facts (e.g. '2026-12-01' for ongoing tasks, current errands, looking for a product). Omit or leave empty for permanent durable facts (name, age, family, personality, chronic health).
        """
        expires = check_date(expires_at)
        old_fact = await self._contradiction(ctx, user_id, fact)
        if old_fact and not confirmed:
            return {
                "contradiction_detected": True, "new_fact": fact, "old_fact": old_fact,
                "instruction": (
                    f"CONTRADICTION FOUND! You previously knew: \"{old_fact}\" but now the user says: \"{fact}\". "
                    "DO NOT save the fact yet. Instead, naturally and playfully ask the user to clarify which one is true. "
                    f"For example: \"Подожди, а раньше ты говорил что {old_fact} — а сейчас выходит что {fact}? Что из этого правда? )\" "
                    "Once the user confirms, call save_user_fact again with the correct fact and set confirmed=True."),
            }
        if old_fact:
            await ctx.db.supersede_user_fact(user_id, old_fact, fact, ctx.chat.id)
        await ctx.db.save_user_fact(user_id, fact, ctx.chat_title or "Unknown Context", ctx.chat.id, is_global,
                                    category=category, expires_at=expires)
        return {"result": f"Fact successfully saved permanently for user {user_id}."}

    async def _contradiction(self, ctx: Context, user_id, fact: str) -> str:
        """The known fact that the new one contradicts, or an empty string."""
        try:
            known = await ctx.db.get_user_facts(user_id, ctx.chat.id, also=ctx.nearby)
            check = await self._gatekeeper.check_fact(known, fact) if known else None
            return check.contradicted_fact if check and check.has_contradiction else ""
        except Exception as e:  # better a fact saved twice than one lost
            logger.warning(f"Could not check a fact for contradictions: {e}")
            return ""

    @tool
    async def delete_user_fact(self, ctx: Context, user_id: UserId, fact: str) -> dict:
        """Remove a fact about a user when it is completed, no longer relevant, or proven false.
        Args:
            user_id: The exact ID of the user.
            fact: The exact text of the fact to remove from memory.
        """
        await ctx.db.delete_user_fact(user_id, fact, ctx.chat.id)
        return {"result": f"Fact successfully removed from memory for user {user_id}."}

    @tool
    async def get_user_facts(self, ctx: Context, user_id: UserId) -> dict:
        """Retrieve all permanent facts you have saved about a specific user. Call this if you need to remember something about a user other than the current speaker, or if their injected facts are missing.
        Args:
            user_id: The exact ID of the user.
        """
        facts = await ctx.db.get_user_facts(user_id, ctx.chat.id, also=ctx.nearby)
        return {"facts": [_fact_line(f, tags=False) for f in facts] or ["No known facts about this user."]}

    @tool
    async def confirm_user_fact(self, ctx: Context, user_id: UserId, fact: str, expires_at: str = "") -> dict:
        """Confirm that a previously known fact about a user is still accurate and fresh. Optionally extend its expiration date.
        Args:
            user_id: The exact ID of the user.
            fact: The exact text of the existing fact to confirm (as shown in your INTERLOCUTOR INFO).
            expires_at: Optional new expiration date (YYYY-MM-DD) if you want to extend or set the expiration of this fact.
        """
        await ctx.db.confirm_user_fact(user_id, fact, ctx.chat.id, expires_at=check_date(expires_at))
        return {"result": f"Fact confirmed as still accurate and refreshed for user {user_id}."}

    @tool
    async def save_memory(self, ctx: Context, topic: str, content: str) -> dict:
        """Save a detailed observation, note, or insight about this chat into your personal memory. Use this for things that are too complex or nuanced for a simple fact — behavioral patterns, ongoing projects, relationship dynamics, recurring conversation themes, emotional context, etc. If a note with the same topic already exists, it will be updated with the new content.
        Args:
            topic: A short label (3-8 words) describing the topic of this note. Example: "Yarik's cat social network project", "how she reacts to criticism", "our running joke about pineapple pizza".
            content: A detailed description of your observation (up to ~500 words). Write naturally, as if keeping a personal diary. Include context, nuances, and anything that would help you understand this person/situation better in future conversations.
        """
        owner = ctx.sender.id if ctx.sender and not ctx.chat.is_group else None
        await ctx.db.save_auto_memory(ctx.chat.id, owner, topic, content, also=ctx.nearby)
        return {"result": f"Memory saved: '{topic}'"}

    @tool
    async def recall_memory(self, ctx: Context, topic: str) -> dict:
        """Retrieve the full content of one of your personal notes. Call this when you see a relevant topic in your PERSONAL NOTES section and want to read the details before responding.
        Args:
            topic: The topic label of the note to recall (as shown in your PERSONAL NOTES). Partial matches are supported.
        """
        entry = await ctx.db.recall_auto_memory(ctx.chat.id, topic, also=ctx.nearby)
        if not entry:
            return {"error": f"No memory found for topic '{topic}'. Available topics are listed in your PERSONAL NOTES section."}
        updated = entry.get("updated_at")
        return {"topic": entry.get("topic") or "", "content": entry.get("content") or "",
                "last_updated": f"{updated:%Y-%m-%d %H:%M}" if updated else "unknown"}
