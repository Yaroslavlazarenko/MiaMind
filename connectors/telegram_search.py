"""Search public Telegram groups/channels and read public previews via the open web."""
import asyncio
import html
import json
import logging
import re
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from core.tools import Connector, Context, tool

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 20.0
EXA_SEARCH_URL = "https://api.exa.ai/search"
CATALOG_SEARCH_URL = "https://telegramchannels.me/search"
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}
RESERVED_TG_PATHS = {
    "s", "c", "iv", "share", "joinchat", "addstickers", "addemoji", "addtheme",
    "addlist", "proxy", "socks", "setlanguage", "bg", "nft", "boost",
    "login", "auth", "k", "a", "z", "contact", "confirm", "dl",
}
USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img",
    "input", "link", "meta", "param", "source", "track", "wbr",
}
SUBSCRIBERS_RE = re.compile(r"([\d\s\u00a0,]+)\s*subscribers?\b", re.IGNORECASE)
MEMBERS_RE = re.compile(r"([\d\s\u00a0,]+)\s*members?\b", re.IGNORECASE)
ONLINE_RE = re.compile(r"([\d\s\u00a0,]+)\s*online\b", re.IGNORECASE)


def _resolve_exa_api_key(config: Any) -> str:
    direct = (getattr(config, "exa_api_key", "") or "").strip()
    if direct:
        return direct
    raw_mcp = getattr(config, "mcp_servers_config", "") or ""
    if isinstance(raw_mcp, str) and raw_mcp.strip():
        try:
            servers = json.loads(raw_mcp)
        except ValueError:
            servers = {}
        if isinstance(servers, dict):
            for name, entry in servers.items():
                if not isinstance(entry, dict):
                    continue
                url = str(entry.get("url") or "").lower()
                if name.lower() == "exa" or "exa.ai" in url:
                    headers = entry.get("headers") or {}
                    if isinstance(headers, dict):
                        for k, v in headers.items():
                            if str(k).lower() == "x-api-key" and str(v).strip():
                                return str(v).strip()
    return ""


def _parse_int(raw: str) -> Optional[int]:
    digits = re.sub(r"[^\d]", "", raw or "")
    return int(digits) if digits else None


def _clean_text(parts: List[str]) -> str:
    text = html.unescape("".join(parts))
    lines = [re.sub(r"[ \t\r]+", " ", line).strip() for line in text.split("\n")]
    collapsed = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", collapsed).strip()


def _parse_target(target: str) -> Tuple[Optional[str], Optional[str]]:
    raw = (target or "").strip()
    if not raw:
        return None, "Target @username or t.me link cannot be empty."

    if re.fullmatch(r"-?\d+", raw):
        return None, "Only public @username or https://t.me/<username> links are allowed (numeric chat IDs are not supported)."

    if raw.startswith("+"):
        return None, "Invite links (+...) are private and cannot be read via public web."

    candidate = raw
    if "://" not in candidate and (
        candidate.lower().startswith("t.me/") or candidate.lower().startswith("telegram.me/")
    ):
        candidate = "https://" + candidate

    if "://" in candidate:
        parsed = urlparse(candidate)
        host = (parsed.netloc or "").lower()
        if host not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me", "telegram.dog"}:
            return None, "Only public @username or https://t.me/<username> links are allowed."
        segments = [seg for seg in parsed.path.split("/") if seg]
        if not segments:
            return None, "Target t.me link is missing a username."
        first = segments[0]
        if first.startswith("+") or first.lower() == "joinchat":
            return None, "Invite links (+... or /joinchat/) are private and cannot be read via public web."
        if first.lower() == "c":
            return None, "Private channel links (t.me/c/...) cannot be read via public web."
        username = segments[1] if first.lower() == "s" and len(segments) >= 2 else first
    else:
        username = raw.lstrip("@")
        if "/" in username:
            return None, "Only public @username or https://t.me/<username> links are allowed."

    if username.lower() in RESERVED_TG_PATHS or not USERNAME_RE.fullmatch(username):
        return None, "Only valid public @username or https://t.me/<username> links are allowed."
    return username, None


def _extract_username_from_url(url: str) -> Optional[str]:
    if not url:
        return None
    parsed = urlparse(url.strip())
    host = (parsed.netloc or "").lower()
    if host not in {"t.me", "www.t.me", "telegram.me", "www.telegram.me", "telegram.dog"}:
        return None
    segments = [seg for seg in parsed.path.split("/") if seg]
    if not segments:
        return None
    first = segments[0]
    if first.startswith("+") or first.lower() in {"joinchat", "c"}:
        return None
    username = segments[1] if first.lower() == "s" and len(segments) >= 2 else first
    if username.lower() in RESERVED_TG_PATHS or not USERNAME_RE.fullmatch(username):
        return None
    return username


class _ProfileHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._stack: List[str] = []
        self._active: Dict[str, Optional[int]] = {
            "title": None,
            "extra": None,
            "description": None,
            "action": None,
        }
        self._ignore_depth: Optional[int] = None
        self.title_parts: List[str] = []
        self.extra_parts: List[str] = []
        self.description_parts: List[str] = []
        self.action_parts: List[str] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr_map = dict(attrs)
        classes = set((attr_map.get("class") or "").split())
        if tag in VOID_TAGS:
            if tag == "br" and self._active["description"] is not None:
                self.description_parts.append("\n")
            return

        self._stack.append(tag)
        depth = len(self._stack)
        if self._ignore_depth is None and "verified-icon" in classes:
            self._ignore_depth = depth
        if self._active["title"] is None and "tgme_page_title" in classes:
            self._active["title"] = depth
        elif self._active["extra"] is None and "tgme_page_extra" in classes:
            self._active["extra"] = depth
        elif self._active["description"] is None and "tgme_page_description" in classes:
            self._active["description"] = depth
        elif self._active["action"] is None and "tgme_action_button_new" in classes:
            self._active["action"] = depth

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag == "br" and self._active["description"] is not None:
            self.description_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID_TAGS or not self._stack:
            return
        depth = len(self._stack)
        for key, target_depth in list(self._active.items()):
            if target_depth == depth:
                self._active[key] = None
        if self._ignore_depth == depth:
            self._ignore_depth = None
        self._stack.pop()

    def handle_data(self, data: str) -> None:
        if self._ignore_depth is not None:
            return
        if self._active["title"] is not None:
            self.title_parts.append(data)
        if self._active["extra"] is not None:
            self.extra_parts.append(data)
        if self._active["description"] is not None:
            self.description_parts.append(data)
        if self._active["action"] is not None:
            self.action_parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")


def _parse_tg_profile_html(html_text: str, username: str) -> Optional[Dict[str, Any]]:
    parser = _ProfileHTMLParser()
    parser.feed(html_text)
    parser.close()

    title = _clean_text(parser.title_parts)
    if not title:
        return None
    extra = _clean_text(parser.extra_parts)
    description = _clean_text(parser.description_parts)
    action = _clean_text(parser.action_parts)

    members_count: Optional[int] = None
    online_count: Optional[int] = None
    chat_type = "user"

    if "start bot" in action.lower() or extra.startswith("@"):
        chat_type = "bot"
    elif (m_sub := SUBSCRIBERS_RE.search(extra)):
        chat_type = "channel"
        members_count = _parse_int(m_sub.group(1))
    elif (m_mem := MEMBERS_RE.search(extra)):
        chat_type = "group"
        members_count = _parse_int(m_mem.group(1))
        if (m_onl := ONLINE_RE.search(extra)):
            online_count = _parse_int(m_onl.group(1))
    elif "send message" in action.lower():
        chat_type = "user"

    result: Dict[str, Any] = {
        "title": title,
        "username": f"@{username}",
        "url": f"https://t.me/{username}",
        "type": chat_type,
        "members_count": members_count,
        "description": description,
    }
    if online_count is not None:
        result["online_count"] = online_count
    return result


class _MessagesHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._stack: List[str] = []
        self._msg: Optional[Dict[str, Any]] = None
        self._msg_depth: Optional[int] = None
        self._reply_depth: Optional[int] = None
        self._text_depth: Optional[int] = None
        self._owner_depth: Optional[int] = None
        self._from_depth: Optional[int] = None
        self._date_depth: Optional[int] = None
        self._views_depth: Optional[int] = None
        self.messages: List[Dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        attr_map = dict(attrs)
        classes = set((attr_map.get("class") or "").split())

        if tag in VOID_TAGS:
            if tag == "br" and self._text_depth is not None and self._msg is not None:
                self._msg["text_parts"].append("\n")
            return

        self._stack.append(tag)
        depth = len(self._stack)

        if self._msg is None:
            post = attr_map.get("data-post") or ""
            if "tgme_widget_message" in classes and "tgme_widget_message_service" not in classes and "/" in post:
                post_id = _parse_int(post.rsplit("/", 1)[-1])
                if post_id is not None:
                    self._msg = {
                        "id": post_id,
                        "text_parts": [],
                        "owner_parts": [],
                        "from_parts": [],
                        "views_parts": [],
                        "date": "",
                        "media": [],
                    }
                    self._msg_depth = depth
            return

        if self._reply_depth is None and "tgme_widget_message_reply" in classes:
            self._reply_depth = depth
            return

        if self._reply_depth is not None:
            return

        if self._text_depth is None and "js-message_text" in classes and "js-message_reply_text" not in classes:
            self._text_depth = depth
        elif self._from_depth is None and "tgme_widget_message_from_author" in classes:
            self._from_depth = depth
        elif self._owner_depth is None and (
            "tgme_widget_message_owner_name" in classes or "tgme_widget_message_author_name" in classes
        ):
            self._owner_depth = depth
        elif self._date_depth is None and "tgme_widget_message_date" in classes:
            self._date_depth = depth
        elif self._views_depth is None and "tgme_widget_message_views" in classes:
            self._views_depth = depth

        if self._date_depth is not None and tag == "time" and attr_map.get("datetime"):
            self._msg["date"] = attr_map["datetime"]

        for cls, label in (
            ("tgme_widget_message_photo_wrap", "photo"),
            ("tgme_widget_message_video_wrap", "video"),
            ("tgme_widget_message_voice_player", "voice"),
            ("tgme_widget_message_document_wrap", "document"),
            ("tgme_widget_message_poll", "poll"),
            ("tgme_widget_message_sticker_wrap", "sticker"),
            ("message_media_not_supported", "media"),
        ):
            if cls in classes and label not in self._msg["media"]:
                self._msg["media"].append(label)

    def handle_startendtag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag == "br" and self._text_depth is not None and self._msg is not None:
            self._msg["text_parts"].append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in VOID_TAGS or not self._stack:
            return
        depth = len(self._stack)

        if self._reply_depth == depth:
            self._reply_depth = None
        if self._text_depth == depth:
            self._text_depth = None
        if self._from_depth == depth:
            self._from_depth = None
        if self._owner_depth == depth:
            self._owner_depth = None
        if self._date_depth == depth:
            self._date_depth = None
        if self._views_depth == depth:
            self._views_depth = None

        if self._msg_depth == depth and self._msg is not None:
            self.messages.append(self._msg)
            self._msg = None
            self._msg_depth = None

        self._stack.pop()

    def handle_data(self, data: str) -> None:
        if self._msg is None or self._reply_depth is not None:
            return
        if self._text_depth is not None:
            self._msg["text_parts"].append(data)
        if self._from_depth is not None:
            self._msg["from_parts"].append(data)
        if self._owner_depth is not None:
            self._msg["owner_parts"].append(data)
        if self._views_depth is not None:
            self._msg["views_parts"].append(data)

    def handle_entityref(self, name: str) -> None:
        self.handle_data(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.handle_data(f"&#{name};")


def _parse_tg_messages_html(html_text: str, username: str) -> List[Dict[str, Any]]:
    parser = _MessagesHTMLParser()
    parser.feed(html_text)
    parser.close()

    parsed: List[Dict[str, Any]] = []
    for raw in parser.messages:
        text = _clean_text(raw["text_parts"])
        if not text and raw["media"]:
            text = " ".join(f"[{m}]" for m in raw["media"])
        sender = _clean_text(raw["from_parts"]) or _clean_text(raw["owner_parts"]) or f"@{username}"
        views = _clean_text(raw["views_parts"])
        msg: Dict[str, Any] = {
            "id": raw["id"],
            "date": raw["date"],
            "sender": sender,
            "text": text,
            "link": f"https://t.me/{username}/{raw['id']}",
        }
        if views:
            msg["views"] = views
        parsed.append(msg)
    return parsed


class TelegramSearch(Connector):
    name = "telegram_search"

    def __init__(self, config: Any):
        self._exa_api_key = _resolve_exa_api_key(config)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(REQUEST_TIMEOUT, connect=5.0),
            follow_redirects=True,
            headers=DEFAULT_HEADERS,
        )
        super().__init__()

    async def prompt(self, ctx: Context) -> str:
        if ctx.aloud:
            return ""
        return (
            "--- TELEGRAM PUBLIC SEARCH ---\n"
            "You can search public Telegram groups and channels on the open web using `search_telegram_groups(query, kind, limit)` "
            "and inspect a specific public channel or group using `read_telegram_group(target, query, limit)` "
            "with its `@username` or `https://t.me/<username>` link. Channels and preview-enabled supergroups return messages from `t.me/s/`; "
            "regular public groups without web previews return verified group metadata (title, description, member count) and an honest notice."
        )

    async def _fetch_profile(self, username: str) -> Optional[Dict[str, Any]]:
        try:
            resp = await self._client.get(f"https://t.me/{username}")
        except httpx.HTTPError as e:
            logger.debug(f"Failed to fetch t.me/{username}: {e}")
            return None
        if resp.status_code >= 400:
            return None
        return _parse_tg_profile_html(resp.text, username)

    async def _discover_via_exa(self, query: str, num_results: int = 35) -> Tuple[List[str], Optional[str]]:
        try:
            resp = await self._client.post(
                EXA_SEARCH_URL,
                headers={"x-api-key": self._exa_api_key},
                json={
                    "query": query,
                    "numResults": num_results,
                    "type": "auto",
                    "includeDomains": ["t.me"],
                },
            )
        except httpx.TimeoutException:
            return [], "Web search timed out while searching public Telegram links."
        except httpx.HTTPError as e:
            logger.warning(f"Exa search failed: {e}")
            return [], f"Web search is unreachable: {type(e).__name__}"

        if resp.status_code >= 400:
            logger.warning(f"Exa search returned HTTP {resp.status_code}: {resp.text[:200]}")
            return [], f"Web search returned HTTP {resp.status_code}."

        try:
            data = resp.json()
        except ValueError:
            return [], "Web search returned invalid JSON."

        usernames: List[str] = []
        seen = set()
        for item in data.get("results") or []:
            if not isinstance(item, dict):
                continue
            username = _extract_username_from_url(item.get("url") or "")
            if username and username.lower() not in seen:
                seen.add(username.lower())
                usernames.append(username)
        return usernames, None

    async def _discover_via_catalog(self, query: str) -> List[str]:
        usernames: List[str] = []
        seen = set()
        if USERNAME_RE.fullmatch(query) and query.lower() not in RESERVED_TG_PATHS:
            seen.add(query.lower())
            usernames.append(query)
        try:
            resp = await self._client.get(CATALOG_SEARCH_URL, params={"search": query})
            if resp.status_code < 400:
                for match in re.findall(r"telegramchannels\.me/(?:channels|groups)/([A-Za-z][A-Za-z0-9_]{3,31})", resp.text):
                    low = match.lower()
                    if low == "dailychannels" and "daily" not in query.lower():
                        continue
                    if low not in RESERVED_TG_PATHS and low not in seen:
                        seen.add(low)
                        usernames.append(match)
        except httpx.HTTPError as e:
            logger.debug(f"Catalog search failed: {e}")
        return usernames

    async def _verify_candidates(self, candidates: List[str], kind: str) -> List[Dict[str, Any]]:
        sem = asyncio.Semaphore(5)

        async def load(u: str) -> Optional[Dict[str, Any]]:
            async with sem:
                return await self._fetch_profile(u)

        profiles = await asyncio.gather(*(load(u) for u in candidates[:30]))
        allowed_types = {"group"} if kind == "groups" else {"channel"} if kind == "channels" else {"group", "channel"}
        return [p for p in profiles if p and p["type"] in allowed_types]

    @tool(web=True)
    async def search_telegram_groups(self, ctx: Context, query: str, kind: str = "all", limit: int = 10) -> dict:
        """Search public Telegram groups and channels on the open web by keywords or topic.
        Returns verified public matches with title, @username, https://t.me/... URL, type ('group' or 'channel'), member count, and description.
        After finding a relevant group or channel, you can pass its @username to `read_telegram_group` to inspect its metadata or recent posts.
        Args:
            query: Search keywords (e.g., 'Köthen Anhalt', 'python', 'недвижимость берлин').
            kind: Filter by chat type: 'all' (both groups and channels, default), 'groups' (only discussion groups/supergroups), or 'channels' (only broadcast channels).
            limit: Maximum number of results to return (1 to 30, default 10).
        """
        cleaned = query.strip()
        if not cleaned:
            return {"error": "Search query cannot be empty."}
        normalized_kind = kind.strip().lower() if kind else "all"
        if normalized_kind not in {"all", "groups", "channels"}:
            return {"error": "kind must be 'all', 'groups', or 'channels'."}
        clamped = max(1, min(int(limit), 30))

        if self._exa_api_key:
            candidates, err = await self._discover_via_exa(cleaned, num_results=min(max(clamped * 3, 25), 50))
            if err and not candidates:
                fallback = await self._discover_via_catalog(cleaned)
                matched = await self._verify_candidates(fallback, normalized_kind) if fallback else []
                if not matched:
                    return {"error": err}
                return {
                    "query": cleaned,
                    "kind": normalized_kind,
                    "groups": matched[:clamped],
                    "count": len(matched[:clamped]),
                    "source": "public_catalog_fallback",
                }

            matched = await self._verify_candidates(candidates, normalized_kind)
            if normalized_kind == "groups" and len(matched) < min(clamped, 3):
                extra_candidates, _ = await self._discover_via_exa(f"{cleaned} group chat", num_results=25)
                seen_lower = {c.lower() for c in candidates}
                new_candidates = [c for c in extra_candidates if c.lower() not in seen_lower]
                if new_candidates:
                    matched.extend(await self._verify_candidates(new_candidates, normalized_kind))
            return {
                "query": cleaned,
                "kind": normalized_kind,
                "groups": matched[:clamped],
                "count": len(matched[:clamped]),
                "source": "exa_web_search",
            }

        fallback = await self._discover_via_catalog(cleaned)
        matched = await self._verify_candidates(fallback, normalized_kind)
        res: Dict[str, Any] = {
            "query": cleaned,
            "kind": normalized_kind,
            "groups": matched[:clamped],
            "count": len(matched[:clamped]),
            "source": "public_catalog_fallback",
        }
        if not matched:
            res["note"] = (
                "EXA_API_KEY is not configured, and the keyless public catalog found no matching groups/channels. "
                "Configure EXA_API_KEY for full web search, or pass a known @username directly to read_telegram_group."
            )
        return res

    @tool(web=True)
    async def read_telegram_group(self, ctx: Context, target: str, query: str = "", limit: int = 15, offset_id: int = 0) -> dict:
        """Inspect a public Telegram channel or group via the open web (t.me and t.me/s/).
        For public channels and preview-enabled supergroups, returns metadata plus recent messages (or filtered matches when `query` is provided).
        For regular public groups without a t.me/s/ web preview, returns verified group metadata and an honest note that message history requires login.
        Args:
            target: Public @username or t.me link of the group/channel (e.g., '@durov' or 'https://t.me/sachsenanhaltinfochat'). Numeric IDs and invite links are not supported.
            query: Optional keyword/phrase to search inside public message history on t.me/s/. Leave empty for the latest posts.
            limit: Maximum number of messages to return (1 to 40, default 15).
            offset_id: Optional Telegram message ID for pagination (returns messages older than this ID).
        """
        username, err = _parse_target(target)
        if err or not username:
            return {"error": err or "Invalid target."}

        clamped = max(1, min(int(limit), 40))
        cleaned_query = query.strip()
        cleaned_offset = max(0, int(offset_id))
        params: Dict[str, Any] = {}
        if cleaned_query:
            params["q"] = cleaned_query
        if cleaned_offset > 0:
            params["before"] = cleaned_offset

        try:
            profile_resp, preview_resp = await asyncio.gather(
                self._client.get(f"https://t.me/{username}"),
                self._client.get(f"https://t.me/s/{username}", params=params or None),
            )
        except httpx.TimeoutException:
            return {"error": f"Timed out while loading https://t.me/{username}."}
        except httpx.HTTPError as e:
            logger.warning(f"Telegram web request failed for @{username}: {e}")
            return {"error": f"Failed to reach Telegram web preview: {type(e).__name__}"}

        if profile_resp.status_code >= 400:
            return {"error": f"Telegram returned HTTP {profile_resp.status_code} for @{username}."}

        profile = _parse_tg_profile_html(profile_resp.text, username)
        if profile is None:
            return {"error": f"Public Telegram group or channel @{username} was not found."}
        if profile["type"] in {"bot", "user"}:
            return {"error": f"@{username} is a Telegram {profile['type']}, not a public group or channel."}

        has_web_preview = (
            preview_resp.status_code < 400
            and (preview_resp.url.path.startswith("/s/") or "tgme_channel_info" in preview_resp.text)
        )
        if not has_web_preview:
            return {
                "group": profile,
                "query": cleaned_query,
                "messages": [],
                "count": 0,
                "messages_available": False,
                "note": (
                    "Telegram does not expose message history for regular public groups on the web without login "
                    "(t.me/s/ web preview is disabled for this group). Only public group metadata is available."
                ),
            }

        messages = _parse_tg_messages_html(preview_resp.text, username)
        seen_ids = {m["id"] for m in messages}

        # t.me/s/ returns up to 20 posts per page; fetch one older page if limit > 20 was requested.
        if clamped > len(messages) and len(messages) >= 20:
            oldest_id = min(m["id"] for m in messages)
            if oldest_id > 1:
                older_params: Dict[str, Any] = {"before": oldest_id}
                if cleaned_query:
                    older_params["q"] = cleaned_query
                try:
                    older_resp = await self._client.get(f"https://t.me/s/{username}", params=older_params)
                    if older_resp.status_code < 400 and (
                        older_resp.url.path.startswith("/s/") or "tgme_channel_info" in older_resp.text
                    ):
                        for msg in _parse_tg_messages_html(older_resp.text, username):
                            if msg["id"] not in seen_ids:
                                seen_ids.add(msg["id"])
                                messages.append(msg)
                except httpx.HTTPError:
                    pass

        messages.sort(key=lambda m: m["id"], reverse=True)
        selected = messages[:clamped]
        result: Dict[str, Any] = {
            "group": profile,
            "query": cleaned_query,
            "messages": selected,
            "count": len(selected),
            "messages_available": True,
        }
        if selected:
            result["next_offset_id"] = min(m["id"] for m in selected)
        return result

    async def close(self) -> None:
        await self._client.aclose()
