from fastmcp import FastMCP
from typing import List, Optional
from core.enums import ToolName

# Initialize FastMCP server
mcp = FastMCP("MiaBotTools")

@mcp.tool(name=ToolName.ADD_REACTION.value)
def add_reaction(emoji: str, message_ids: Optional[List[int]] = None) -> str:
    """Add a reaction emoji to one or more messages. Available reactions: 👍, 👎, ❤, 🔥, 🥰, 👏, 😁, 🤔, 🤯, 😱, 🤬, 😢, 🎉, 🤩, 🤮, 💩, 🙏, 👌, 🕊, 🤡, 🥱, 🥴, 😍, 🐳, ❤‍🔥, 🌚, 🌭, 💯, 🤣, ⚡, 🍌, 🏆, 💔, 🤨, 😐, 🍓, 🍾, 💋, 🖕, 😈, 😴, 😭, 🤓, 👻, 👨‍💻, 👀, 🎃, 🙈.
    Args:
        emoji: The emoji reaction to add.
        message_ids: A list containing 1 to 10 Telegram message IDs. If not specified, the reaction will be added to the current message.
    """
    return f"Reacted with {emoji}"

@mcp.tool(name=ToolName.REPLY_TO_MESSAGE.value)
def reply_to_message(message_id: int, quote: str = "") -> str:
    """Reply to a specific message by its Telegram message ID. Use this when you want to reference or respond to a particular message from the chat history.
    Args:
        message_id: The Telegram message ID to reply to.
        quote: Optional. A specific text quote from the message to highlight exactly what you are replying to.
    """
    return f"Replying to {message_id} with quote: {quote}"

@mcp.tool(name=ToolName.EDIT_MESSAGE.value)
def edit_message(message_id: int, new_text: str) -> str:
    """Отредактировать своё собственное ранее отправленное сообщение в Telegram.
    Используй ЭТОТ ИНСТРУМЕНТ ИСКЛЮЧИТЕЛЬНО для исправления опечаток, ошибок в словах, неверных цифр, сломанного форматирования или случайных оговорок в тексте сообщения.
    СТРОГО ЗАПРЕЩЕНО использовать редактирование для манипуляций, подмены контекста, стирания прошлых слов в спорах или изменения исходного смысла сказанного. Все изменения логируются в истории!
    Args:
        message_id: ID твоего собственного сообщения в Telegram, которое нужно исправить (из метки [MsgID: ...]).
        new_text: Исправленный полный текст сообщения.
    """
    return f"Editing message {message_id} to: {new_text}"

@mcp.tool(name=ToolName.SEND_STICKER.value)
def send_sticker(emotion: str) -> str:
    """[DEPRECATED] Send a random sticker based on emotion. Prefer send_specific_sticker if you know the exact sticker you want.
    Args:
        emotion: The core emotion you want to express (e.g., 'happy', 'sad', 'angry', 'love', 'laughing').
    """
    return f"Sending {emotion} sticker"

@mcp.tool(name=ToolName.SEND_SPECIFIC_STICKER.value)
def send_specific_sticker(sticker_id: str) -> str:
    """Send an exact sticker from your catalog. 
    Args:
        sticker_id: The unique ID of the sticker.
    """
    return f"Sending specific sticker {sticker_id}"

@mcp.tool(name=ToolName.SEARCH_STICKERS.value)
def search_stickers(emotion: str, query: str = "") -> str:
    """Search your sticker catalog to find the exact ID of a sticker to send. Call this when you want to send a sticker but don't know the ID.
    Args:
        emotion: The primary emotion (e.g., 'happy', 'sad', 'angry').
        query: Optional textual description of what you are looking for.
    """
    return f"Searching stickers for {emotion} {query}"

@mcp.tool(name=ToolName.SEND_VOICE.value)
def send_voice(
    text_to_speak: str,
    instruction: str = "",
    language: str = "auto",
    voice: Optional[str] = "female",
    speed: float = 1.0,
) -> str:
    """Send a voice message instead of a text message. Use this when you want to feel more intimate, lively, conveying genuine emotion, whispering, narrating a podcast, or when the user asks for a voice note.

    IMPORTANT PROMPTING GUIDELINES FOR VOICE:
    1. Always write `instruction` IN THE EXACT SAME LANGUAGE as `text_to_speak`!
       This instruction is passed directly as the voice model's system instruction, so writing it in the target language keeps the voice, accent, and delivery 100% locked to that language (NEVER write English instructions for Russian/Ukrainian/German audio!).
       Examples:
       - Russian: instruction="Ты — диктор Мия. Прочитай текст вслух дословно, тёплым, живым и слегка игривым женским голосом, строго по-русски, без перевода и без перехода на английский язык. Не добавляй отсебятины."
       - Ukrainian: instruction="Ти — дикторка Мія. Прочитай текст вголос дослівно, теплим і жвавим жіночим голосом, суворо українською мовою, без перекладу й без переходу на англійську."
       - German: instruction="Du bist Sprecherin Mia. Lies den Text wortwörtlich mit warmer, lebendiger weiblicher Stimme ausschließlich auf Deutsch vor, ohne ins Englische zu wechseln."
       - English: instruction="You are Mia. Read the text aloud verbatim in a warm, lively, expressive female voice without adding extra commentary."
    2. Keep `text_to_speak` as clean spoken text in the target language. Do NOT put English tags like `[Speak in ...]` or `<laughs>` into Russian/Ukrainian/German text, as English tags cause the voice model to switch into English! Express tone, warmth, whispering, pauses, or emotion inside `instruction` (in the target language).
    3. Speech Speed: Use the numeric `speed` parameter (0.5 to 2.0, default 1.0) whenever you want slower/faster speech (e.g., `0.75`–`0.85` for slow clear pronunciation, `1.2`–`1.4` for faster delivery). Do NOT duplicate speed instructions inside `instruction`.

    Args:
        text_to_speak: Clean text to be spoken aloud verbatim.
        instruction: Voice/acting system instruction written STRICTLY in the same language as `text_to_speak` (tone, mood, narrator role, and strict verbatim single-speaker rule).
        language: Language hint ('auto', 'ru', 'uk', 'en', 'de', etc.).
        voice: Voice gender or name for speech synthesis. Defaults to 'female' (alias for Fola). Use 'male' (alias for Puck) for male speech. Concrete voices also supported: 'Aoede', 'Kore', 'Zephyr', 'Charon', 'Fenrir'.
        speed: Playback speed multiplier from 0.5 (half speed) to 2.0 (double speed). Default is 1.0.
    """
    return f"Sending voice message"

@mcp.tool(name=ToolName.SEARCH_MUSIC.value)
def search_music(query: str, limit: int = 5) -> str:
    """Search for music tracks across major platforms (SoundCloud, MP3 databases) to inspect available tracks, artists, versions (original vs remix), and durations before sending.
    Call this FIRST when asked for a song so you can see exact matching versions and their track IDs.
    Args:
        query: The song title and/or artist name to search for (e.g. 'Rammstein Du Hast', 'Nirvana Smells Like Teen Spirit').
        limit: Maximum results to return (default 5).
    """
    return f"Searching music for: {query}"

@mcp.tool(name=ToolName.SEND_MUSIC.value)
def send_music(track_id: Optional[str] = None, query: Optional[str] = None, caption: Optional[str] = None) -> str:
    """Send a music track to the Telegram chat as a playable audio file (mp3) with player, title, and artist.
    Args:
        track_id: The exact track ID obtained from search_music (e.g. 'sc_422025744' or 'bob_27897'). Strongly recommended!
        query: Fallback query if calling without prior search (e.g. 'Rammstein Du Hast').
        caption: Optional short comment or caption from Mia to accompany the track.
    """
    return f"Sending music: {track_id or query}"

@mcp.tool(name=ToolName.GENERATE_IMAGE.value)
def generate_image(
    prompt: str,
    aspect_ratio: str = "auto",
    image_size: str = "auto",
    use_group_avatar: bool = False,
    reference_message_ids: Optional[List[int]] = None,
    reference_avatar_users: Optional[List[str]] = None,
    caption: Optional[str] = None
) -> str:
    """Generate high-quality AI artwork, photo, or illustration using Google Imagen 3 (gemini-3.1-flash-image).
    Use this when the user asks to draw, generate, or create an image, photo, art, or avatar.
    Args:
        prompt: Detailed description of the image to generate (scene, objects, style, mood, lighting). For modifications, describe what to change and what to preserve from the reference.
        aspect_ratio: Exact image aspect ratio: '1:1' (square, avatar), '9:16' (vertical phone wallpaper, stories), '16:9' (wide landscape, desktop wallpaper), '4:3', '3:4', '3:2', '2:3', '4:5', '5:4', '21:9' (ultrawide banner), '1:4', '4:1', '1:8', '8:1', or 'auto' (model default, usually 1:1). Always specify explicitly when a non-square format fits the request.
        image_size: Output resolution tier: '512' (small fast preview), '1K' (standard ~1024px), '2K' (high-res ~2048px), '4K' (ultra-high-res ~4096px), or 'auto' (default). Use '2K' or '4K' when high resolution, crisp detail, or wallpaper quality is requested.
        use_group_avatar: Set to TRUE if the user asks to use, edit, improve, or restyle the GROUP/CHAT AVATAR (e.g. 'возьми аву группы', 'сделай нашу аву группы круче', 'сделай день на аве группы'). You have full access to the group's photo!
        reference_message_ids: Optional list of past message IDs containing photos in the chat to use as visual reference (e.g. [79230]). The system downloads and feeds the exact image files to the model.
        reference_avatar_users: Optional list of usernames, names, or IDs whose profile avatars should be used as reference (e.g. ['me', '@aleii', 'Мишаня']). You can pass MULTIPLE users to generate them together in one photo!
        caption: Optional short comment or caption from Mia to accompany the generated image.
    """
    return f"Generating image for prompt: {prompt}"

@mcp.tool(name=ToolName.SEARCH_HISTORY.value)
def search_history(query: str, limit: int = 10) -> str:
    """Search the full permanent chat history for specific keywords or phrases.
    Returns matching messages with their Telegram Message ID [MsgID: ...] and timestamp [YYYY-MM-DD HH:MM].
    Args:
        query: The keyword or phrase to search for.
        limit: The maximum number of messages to return (default 10).
    """
    return f"Searching history for {query}"

@mcp.tool(name=ToolName.GET_HISTORY_BY_DATE.value)
def get_history_by_date(date: str = "", from_start: bool = False, days_ago: Optional[int] = None, limit: int = 20) -> str:
    """Retrieve messages from chat history for a specific calendar date (e.g. '2026-05-24'), or from the very beginning of the chat (from_start=True), or by days_ago (0 for today, 1 for yesterday).
    Returns messages with their Telegram Message ID [MsgID: ...] and timestamp [YYYY-MM-DD HH:MM].
    Args:
        date: Specific date in YYYY-MM-DD format (e.g. '2026-05-24'). Use this when you know or see the date in chat archive stats.
        from_start: If True, fetches the very first messages from the beginning of this chat history.
        days_ago: Number of days ago (0 for today, 1 for yesterday, etc.). Used if date is not specified.
        limit: The maximum number of messages to return (default 20, max 100).
    """
    return f"Getting history: date={date}, from_start={from_start}, days_ago={days_ago}, limit={limit}"

@mcp.tool(name=ToolName.IGNORE_MESSAGE.value)
def ignore_message(reason: str) -> str:
    """Call this tool if you realize you shouldn't respond to this message after all (e.g. you searched history and found nothing, or realized the users are talking to each other and you shouldn't intrude). This will silently cancel your response.
    Args:
        reason: The reason why you are choosing to ignore the message.
    """
    return f"Ignoring message: {reason}"

@mcp.tool(name=ToolName.GET_GROUP_INFO.value)
def get_group_info() -> str:
    """Get real-time information about the current group chat, including the total number of members and a list of group administrators. This is only useful in group chats.
    """
    return f"Getting group info..."

@mcp.tool(name=ToolName.SAVE_USER_FACT.value)
def save_user_fact(user_id: int, fact: str, is_global: bool = False, category: str = "other", confirmed: bool = False, expires_at: str = "") -> str:
    """Save an important fact about a user into your memory.
    Args:
        user_id: The exact Telegram ID of the user. You can find this in the [INTERLOCUTOR INFO] section.
        fact: A concise, clear sentence describing what you learned about the user.
        is_global: Set to True ONLY IF this is a completely harmless, public fact (e.g. 'likes pizza') that is safe to bring up in public group chats. Set to False if this is a personal secret, private context, or sensitive info.
        category: The category of this fact. Valid values: 'character' (personality traits, communication style, temperament, humor, sensitivities, emotional habits), 'preference' (likes/dislikes, tastes), 'personal' (age, name, appearance, health), 'work' (job, studies, projects), 'relationship' (family, friends, romantic), 'other' (anything else).
        confirmed: Set to True ONLY when you are re-saving a fact after the user has confirmed it resolves a previously detected contradiction. This skips the contradiction check.
        expires_at: Optional expiration date in YYYY-MM-DD format for temporary facts (e.g. '2026-12-01' for ongoing tasks, current errands, looking for a product). Omit or leave empty for permanent durable facts (name, age, family, personality, chronic health).
    """
    return f"Saving fact for user {user_id}"

@mcp.tool(name=ToolName.DELETE_USER_FACT.value)
def delete_user_fact(user_id: int, fact: str) -> str:
    """Remove a fact about a user when it is completed, no longer relevant, or proven false.
    Args:
        user_id: The exact Telegram ID of the user.
        fact: The exact text of the fact to remove from memory.
    """
    return f"Deleting fact for user {user_id}"

@mcp.tool(name=ToolName.GET_USER_FACTS.value)
def get_user_facts(user_id: int) -> str:
    """Retrieve all permanent facts you have saved about a specific user. Call this if you need to remember something about a user other than the current speaker, or if their injected facts are missing.
    Args:
        user_id: The exact Telegram ID of the user.
    """
    return f"Fetching facts for user {user_id}"

@mcp.tool(name=ToolName.ANALYZE_PAST_MEDIA.value)
def analyze_past_media(file_id: str, specific_question: str = "") -> str:
    """Fetch and view the full, original image, video, or PDF document from the chat history. Use this if you need to look closer at a photo, video, or PDF sent previously that only has a text placeholder/summary in your history.
    Args:
        file_id: The exact Telegram FileID found in the history placeholder (e.g. FileID: AgAD...).
        specific_question: Optional. What specifically do you want to look for in this image/video/PDF?
    """
    return f"Fetching raw media {file_id}..."

@mcp.tool(name=ToolName.DOWNLOAD_MEDIA_TO_DISK.value)
def download_media_to_disk(file_id: str) -> str:
    """CRITICAL: You MUST call this tool FIRST if you intend to use any external tool that requires a local `file_path` (like reverse_image_search). Telegram media is kept in RAM. This tool saves it to disk and returns the absolute path so you can pass it to other tools.
    Args:
        file_id: The exact Telegram FileID of the media.
    """
    return f"Downloading media {file_id} to disk..."

@mcp.tool(name=ToolName.GET_PROFILE_PHOTO.value)
def get_profile_photo(user_id: Optional[int] = None) -> str:
    """Retrieve the Telegram profile photo of yourself (Mia) or another user in the chat so you can see them/yourself.
    Args:
        user_id: Optional. The Telegram ID of the user whose profile photo you want to retrieve. If not specified or None, retrieves your own (Mia's) profile photo.
    """
    return f"Fetching profile photo for user {user_id if user_id else 'Mia'}..."

@mcp.tool(name=ToolName.CONFIRM_USER_FACT.value)
def confirm_user_fact(user_id: int, fact: str, expires_at: str = "") -> str:
    """Confirm that a previously known fact about a user is still accurate and fresh. Optionally extend its expiration date.
    Args:
        user_id: The exact Telegram ID of the user.
        fact: The exact text of the existing fact to confirm (as shown in your INTERLOCUTOR INFO).
        expires_at: Optional new expiration date (YYYY-MM-DD) if you want to extend or set the expiration of this fact.
    """
    return f"Confirming fact for user {user_id}"

@mcp.tool(name=ToolName.SAVE_MEMORY.value)
def save_memory(topic: str, content: str) -> str:
    """Save a detailed observation, note, or insight about this chat into your personal memory. Use this for things that are too complex or nuanced for a simple fact — behavioral patterns, ongoing projects, relationship dynamics, recurring conversation themes, emotional context, etc. If a note with the same topic already exists, it will be updated with the new content.
    Args:
        topic: A short label (3-8 words) describing the topic of this note. Example: "Yarik's cat social network project", "how she reacts to criticism", "our running joke about pineapple pizza".
        content: A detailed description of your observation (up to ~500 words). Write naturally, as if keeping a personal diary. Include context, nuances, and anything that would help you understand this person/situation better in future conversations.
    """
    return f"Saving memory: {topic}"

@mcp.tool(name=ToolName.RECALL_MEMORY.value)
def recall_memory(topic: str) -> str:
    """Retrieve the full content of one of your personal notes. Call this when you see a relevant topic in your PERSONAL NOTES section and want to read the details before responding.
    Args:
        topic: The topic label of the note to recall (as shown in your PERSONAL NOTES). Partial matches are supported.
    """
    return f"Recalling memory: {topic}"

@mcp.tool(name=ToolName.QUEUE_RESEARCH_TOPIC.value)
def queue_research_topic(search_query: str, topic_label: str) -> str:
    """Note down a topic or specific question you want to look up on the web later.
    Call this when a subject catches your curiosity during conversation — a hobby, a craft technique,
    a car issue, game lore, science, book, or technical concept that you want to research deeper.
    In future research cycles, you will consider these saved curiosity topics alongside new spontaneous ideas.
    Once researched, the findings are saved to your knowledge, and this note is automatically removed.
    Args:
        search_query: The specific web search query you want to run (e.g., 'skoda fabia 2008 suspension knock causes', 'papermache cosplay props strengthening techniques').
        topic_label: Short name of the topic (e.g., 'Skoda Fabia suspension issues', 'Papermache strengthening').
    """
    return f"Queued research topic: {topic_label}"

@mcp.tool(name=ToolName.SCHEDULE_TASK.value)
def schedule_task(
    task_description: str,
    delay_minutes: Optional[int] = None,
    run_at_datetime: Optional[str] = None,
    is_recurring: bool = False,
    interval_minutes: Optional[int] = None
) -> str:
    """Schedule a future task or reminder for yourself (Mia) to perform in this chat.
    When the scheduled time arrives, you will wake up and send a response/action to the chat.
    Use this when the user asks you to remind them of something, send a message in the future, or repeat an action periodically.
    Args:
        task_description: Detailed instruction of what to do/say when triggered (e.g., 'Напомни размяться и выпить воды', 'Пожелай доброго утра и расскажи анекдот').
        delay_minutes: Optional. Run once after this many minutes from now (e.g., 15, 60, 120).
        run_at_datetime: Optional. Specific time or date to run (e.g., '09:00', '2026-09-05 14:00', ISO format). Interpreted in local Odessa time (Europe/Kyiv).
        is_recurring: Set to True for periodic/recurring tasks, False for one-time tasks.
        interval_minutes: Required if is_recurring=True. Repeat interval in minutes. NOTE: Minimum allowed interval is 30 minutes to prevent spam. E.g., 60 (hourly), 1440 (daily).
    """
    return f"Scheduling task: {task_description}"

@mcp.tool(name=ToolName.LIST_SCHEDULED_TASKS.value)
def list_scheduled_tasks() -> str:
    """View all currently active scheduled tasks and reminders in this chat.
    Call this when the user asks what tasks, reminders, or schedules are set up.
    """
    return "Listing scheduled tasks..."

@mcp.tool(name=ToolName.DELETE_SCHEDULED_TASK.value)
def delete_scheduled_task(task_id: str) -> str:
    """Cancel and delete an existing scheduled task or reminder in this chat by its ID.
    If you do not know the task ID, call list_scheduled_tasks first.
    Args:
        task_id: The exact ID of the task to cancel (e.g. 'task_a1b2c3').
    """
    return f"Deleting scheduled task: {task_id}"

@mcp.tool(name=ToolName.EDIT_SCHEDULED_TASK.value)
def edit_scheduled_task(
    task_id: str,
    new_description: Optional[str] = None,
    new_interval_minutes: Optional[int] = None
) -> str:
    """Modify an existing scheduled task or reminder (e.g. update instructions, add links/sources, or change recurrence interval).
    Args:
        task_id: The ID of the task to edit (e.g. 'task_1b7803'). If unknown, call list_scheduled_tasks first.
        new_description: The updated instructions for what to do when the task runs.
        new_interval_minutes: Optional updated repeat interval in minutes (minimum 30 minutes).
    """
    return f"Editing scheduled task: {task_id}"

@mcp.tool(name=ToolName.SEND_WIDGET.value)
def send_widget(html: str, caption: str = "", height: Optional[int] = None, width: Optional[int] = None) -> str:
    """Send a rich, interactive HTML/JS widget in Telegram (Bot API 10.4 Widgets).
    Use this to display live dynamic widgets in chat: mini-games, weather forecasts, interactive cards, status trackers, timers, visual calculators, quizzes, or interactive dashboards.
    The widget is an inline HTML document that renders natively inside the Telegram message bubble.

    Args:
        html: Self-contained HTML code with inline <style> and <script>. Max 32KB raw HTML (must compress under 4KB zlib).
              CRITICAL TELEGRAM WIDGET CSS & RUNTIME RULES:
              1. COMPLETE OFFLINE SANDBOX: The widget JavaScript engine is completely OFFLINE! Any call to `fetch()`, `XMLHttpRequest`, or `WebSocket` will crash with `NetworkDisabledError`. You must NEVER write `fetch()` inside the widget JS. Instead, find the data (e.g. weather, temperature, stocks) yourself via your tools first, and BAKE / INLINE the actual values directly into the HTML markup before sending!
              2. NEVER use `height: 100vh` or `vh` units! The Telegram documentation states height-relative units (vh) are completely unsupported in the widget engine.
              3. Do NOT hardcode fixed pixel outer boxes with margins (e.g. `margin: 15px; width: 350px`). The widget bubble itself is the canvas. Use `width: 100%; box-sizing: border-box;`.
              4. Use `padding: 12px 14px;` or rely on native styles. Use `var(--tg-theme-bg-color, #1e1e1e)` and `var(--tg-theme-text-color, #ffffff)`.
              5. Leave `height` and `width` as None (0) for automatic natural content height (50-600px), unless a specific fixed canvas is needed.
        caption: Optional text caption shown alongside the widget.
        height: Optional fixed height in logical pixels (range 50-600). Prefer None (auto).
        width: Optional fixed width in logical pixels. Prefer None (auto bubble width).
    
    IMPORTANT AVAILABILITY RULE:
    In production Telegram, widgets can ONLY be sent to PRIVATE chats (DMs). In group chats, Telegram Bot API rejects widgets with INPUT_MEDIA_WIDGET_NOT_ALLOWED.
    If you are in a group chat, do NOT call send_widget; instead, invite the user in text to open a private chat with you to play/view the widget!
    """
    return f"Sending widget with caption: {caption}"

@mcp.tool(name=ToolName.EDIT_WIDGET.value)
def edit_widget(message_id: int, chat_data: str) -> str:
    """Update dynamic state data of a previously sent Telegram widget without re-sending the whole message.
    Args:
        message_id: Telegram message ID of the widget message to update.
        chat_data: New state data string (0-1024 bytes) that the widget reads via TelegramWidget.chatData.
    """
    return f"Editing widget {message_id} data"

@mcp.tool(name=ToolName.WATCH_TIKTOK.value)
def watch_tiktok(url: str) -> str:
    """Download and visually watch/analyze a TikTok video or photo slideshow (tiktok.com, vm.tiktok.com, vt.tiktok.com).
    Call this whenever a user refers to a TikTok link from chat history (or sends one that wasn't auto-analyzed yet) so you can actually see the video frames, read on-screen text, and hear the audio.
    NEVER use check_url, fetch_web_page, web_fetch_exa, or ask_grok for TikTok links — they only see blocked HTML metadata, whereas watch_tiktok downloads and shows you the actual video/slides.
    Args:
        url: The TikTok URL (e.g. 'https://vm.tiktok.com/ZN8Q5gbXN/' or 'https://www.tiktok.com/@user/video/123...').
    """
    return f"Watching TikTok: {url}"

# Export the raw functions for Gemini
local_tools_list = [
    add_reaction,
    reply_to_message,
    edit_message,
    send_sticker,
    send_specific_sticker,
    search_stickers,
    send_voice,
    search_music,
    send_music,
    generate_image,
    search_history,
    get_history_by_date,
    ignore_message,
    get_group_info,
    save_user_fact,
    delete_user_fact,
    get_user_facts,
    analyze_past_media,
    download_media_to_disk,
    get_profile_photo,
    confirm_user_fact,
    save_memory,
    recall_memory,
    schedule_task,
    list_scheduled_tasks,
    delete_scheduled_task,
    edit_scheduled_task,
    queue_research_topic,
    watch_tiktok
]

# Tools safe for Gatekeeper to use (read-only)
gatekeeper_tools_list = [
    search_history,
    get_history_by_date
]
