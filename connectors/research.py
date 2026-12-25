"""Mia's own knowledge of the world: what she has read, and what she wants to read about."""
from core.tools import Connector, Context, tool

RULE = (
    "--- RESEARCH & KNOWLEDGE EXPANSION ---\n"
    "If a subject catches your genuine curiosity during conversation (a hobby, crafting technique, car problem, game lore, book, or technical concept) that you want to look into deeper, call `queue_research_topic(search_query, topic_label)`. You just note it down for yourself. In future research cycles, you will see your saved curiosity notes alongside new spontaneous thoughts and choose what interests you most right now. Once researched, the knowledge becomes part of your own world view, and the note is removed."
)


class Research(Connector):
    name = "research"

    def __init__(self, world_memory):
        super().__init__()
        self._world_memory = world_memory

    async def prompt(self, ctx: Context) -> str:
        settings = await ctx.db.get_system_settings()
        limit = settings.get("proactive", {}).get("world_memory_max_chars", 8000)
        knowledge = await self._world_memory.get_memory_for_injection(max_chars=limit)
        rule = "" if ctx.aloud else RULE + "\n\n"
        if not knowledge:
            return rule.strip()
        return (
            f"{rule}--- YOUR WORLD KNOWLEDGE (accumulated by your own research) ---\n"
            "You researched these topics yourself out of curiosity. You can reference this knowledge naturally in conversations, "
            "but don't force it — only bring it up when it's relevant.\n"
            f"{knowledge}\n---")

    @tool
    async def queue_research_topic(self, ctx: Context, search_query: str, topic_label: str) -> dict:
        """Note down a topic or specific question you want to look up on the web later.
        Call this when a subject catches your curiosity during conversation — a hobby, a craft technique,
        a car issue, game lore, science, book, or technical concept that you want to research deeper.
        In future research cycles, you will consider these saved curiosity topics alongside new spontaneous ideas.
        Once researched, the findings are saved to your knowledge, and this note is automatically removed.
        Args:
            search_query: The specific web search query you want to run (e.g., 'skoda fabia 2008 suspension knock causes', 'papermache cosplay props strengthening techniques').
            topic_label: Short name of the topic (e.g., 'Skoda Fabia suspension issues', 'Papermache strengthening').
        """
        await ctx.db.queue_research_topic(ctx.chat.id, ctx.sender.id if ctx.sender else None, search_query, topic_label)
        return {"result": f"Noted '{topic_label}'. You will consider researching this during future research cycles!"}
