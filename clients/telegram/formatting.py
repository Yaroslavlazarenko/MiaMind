"""Telegram's HTML, its limits and its errors."""
import re

HTML_TAGS = {"b", "strong", "i", "em", "u", "ins", "s", "strike", "del", "tg-spoiler", "span", "a", "code", "pre", "blockquote"}
MAX_TEXT = 4096
MAX_CAPTION = 1024

TAG = re.compile(r"<\s*(/)?\s*([a-zA-Z0-9_-]+)(?:\s+([^>]*))?>")

# The only emoji that a bot may use as reactions: https://core.telegram.org/bots/api#reactiontypeemoji
REACTIONS = {
    "👍", "👎", "❤", "🔥", "🥰", "👏", "😁", "🤔", "🤯", "😱", "🤬", "😢", "🎉",
    "🤩", "🤮", "💩", "🙏", "👌", "🕊", "🤡", "🥱", "🥴", "😍", "🐳", "❤‍🔥",
    "🌚", "🌭", "💯", "🤣", "⚡", "🍌", "🏆", "💔", "🤨", "😐", "🍓", "🍾",
    "💋", "🖕", "😈", "😴", "😭", "🤓", "👻", "👨‍💻", "👀", "🎃", "🙈", "😇",
    "😨", "🤝", "✍", "🤗", "🫡", "🎅", "🎄", "☃", "💅", "🤪", "🗿", "🆒",
    "💘", "🙉", "🦄", "😘", "💊", "🙊", "😎", "👾", "🤷‍♂", "🤷", "🤷‍♀", "😡",
}


def reaction(emoji: str) -> str:
    """The emoji as Telegram wants it, or an empty string if it is not allowed."""
    emoji = (emoji or "").strip().replace("\ufe0f", "")
    return emoji if emoji in REACTIONS else ""


def is_permission_error(error: Exception) -> bool:
    text = str(error).lower()
    return any(sign in text for sign in (
        "not enough rights", "forbidden", "blocked", "chat not found", "user is deactivated", "bot was kicked",
        "have no rights", "bot is not a member", "need administrator rights", "chat_write_forbidden"))


def _wrap(text: str, limit: int) -> list:
    """Cut a text that is longer than one message, at a line or a space if there is one."""
    pieces = []
    while len(text) > limit:
        cut = max(text.rfind("\n", 0, limit), text.rfind(" ", 0, limit))
        cut = cut if cut > limit // 2 else limit
        pieces.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    return pieces + [text] if text else pieces


def split_html(text: str) -> list:
    """One message per paragraph. A tag that stays open is closed at the end and opened again in the next message."""
    text = text.replace("\\n", "\n")
    text = re.sub(r"<\s*br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<\s*hr\s*/?>|<\s*/p\s*>", "\n\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<\s*p\s*>", "", text, flags=re.IGNORECASE)
    paragraphs = [piece for p in re.split(r"\n{2,}", text) if p.strip() for piece in _wrap(p.strip(), MAX_TEXT - 300)]

    messages, still_open = [], []  # still_open: (name, whole tag)
    for paragraph in paragraphs:
        start = "".join(tag for _, tag in still_open)
        for match in TAG.finditer(paragraph):
            name = match[2].lower()
            if name not in HTML_TAGS or match[0].endswith("/>"):
                continue
            if not match[1]:
                still_open.append((name, match[0]))
            else:
                last = next((i for i in range(len(still_open) - 1, -1, -1) if still_open[i][0] == name), None)
                if last is not None:
                    still_open.pop(last)
        messages.append(start + paragraph + "".join(f"</{name}>" for name, _ in reversed(still_open)))
    return messages
