import asyncio
import json
from types import SimpleNamespace

import httpx

import connectors
from connectors.telegram_search import TelegramSearch, _resolve_exa_api_key
from core.config import Config
from core.tools import Context, run_tool


def _ctx(aloud: bool = False) -> Context:
    return Context(chat=SimpleNamespace(id=1, is_group=False), db=None, llm=None, aloud=aloud)


def _profile_html(title: str, extra: str = "", desc: str = "", action: str = "View in Telegram") -> str:
    extra_div = f'<div class="tgme_page_extra">{extra}</div>' if extra else ""
    desc_div = f'<div class="tgme_page_description">{desc}</div>' if desc else ""
    action_a = f'<a class="tgme_action_button_new shine" href="tg://resolve">{action}</a>' if action else ""
    return (
        "<!DOCTYPE html><html><body>"
        f'<div class="tgme_page_title"><span dir="auto">{title}</span><i class="verified-icon"> ✔</i></div>'
        f"{extra_div}{desc_div}{action_a}"
        "</body></html>"
    )


def _preview_html(username: str, messages_html: str) -> str:
    return (
        "<!DOCTYPE html><html><body>"
        '<div class="tgme_channel_info_header"></div>'
        f'<section class="tgme_channel_history">{messages_html}</section>'
        "</body></html>"
    )


def _msg_html(
    username: str,
    msg_id: int,
    text: str,
    author: str = "Channel Author",
    dt: str = "2026-12-09T19:30:05+00:00",
    views: str = "1.2K",
    reply_text: str = "",
    photo: bool = False,
) -> str:
    reply_block = ""
    if reply_text:
        reply_block = (
            f'<a class="tgme_widget_message_reply" href="https://t.me/{username}/{msg_id - 1}">'
            '<div class="tgme_widget_message_author"><span class="tgme_widget_message_author_name">Quoted User</span></div>'
            f'<div class="tgme_widget_message_text js-message_reply_text" dir="auto">{reply_text}</div>'
            "</a>"
        )
    text_block = f'<div class="tgme_widget_message_text js-message_text" dir="auto">{text}</div>' if text else ""
    photo_block = '<a class="tgme_widget_message_photo_wrap" href="#"></a>' if photo else ""
    return (
        '<div class="tgme_widget_message_wrap">'
        f'<div class="tgme_widget_message" data-post="{username}/{msg_id}">'
        '<div class="tgme_widget_message_bubble">'
        f'<div class="tgme_widget_message_author"><a class="tgme_widget_message_owner_name"><span dir="auto">{author}</span></a></div>'
        f"{reply_block}{text_block}{photo_block}"
        '<div class="tgme_widget_message_footer"><div class="tgme_widget_message_info">'
        f'<span class="tgme_widget_message_views">{views}</span>'
        f'<span class="tgme_widget_message_meta"><span class="tgme_widget_message_from_author">{author}</span>'
        f'<a class="tgme_widget_message_date" href="https://t.me/{username}/{msg_id}">'
        f'<time datetime="{dt}">19:30</time></a></span>'
        "</div></div></div></div></div>"
    )


def test_telegram_search_starts_without_exa_key_and_resolves_from_mcp():
    cfg = Config(_env_file=None, exa_api_key="", mcp_servers_config="{}")
    cfg.connectors = "history, telegram_search"
    made = connectors.create(connectors.Services(cfg, None, None, None, None, None, None))
    assert [c.name for c in made] == ["history", "telegram_search"]
    asyncio.run(made[1].close())

    mcp_cfg = Config(
        _env_file=None,
        exa_api_key="",
        mcp_servers_config=json.dumps({"exa": {"url": "https://mcp.exa.ai/mcp", "headers": {"x-api-key": "exa_from_mcp"}}}),
    )
    assert _resolve_exa_api_key(mcp_cfg) == "exa_from_mcp"
    direct_cfg = Config(_env_file=None, exa_api_key="exa_direct", mcp_servers_config="{}")
    assert _resolve_exa_api_key(direct_cfg) == "exa_direct"


def test_telegram_search_prompt_hidden_when_aloud():
    connector = TelegramSearch(Config(_env_file=None, exa_api_key=""))
    assert "search_telegram_groups" in asyncio.run(connector.prompt(_ctx(aloud=False)))
    assert asyncio.run(connector.prompt(_ctx(aloud=True))) == ""
    asyncio.run(connector.close())


def test_search_telegram_groups_filters_and_enriches_via_t_me():
    exa_queries = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://api.exa.ai/search":
            body = json.loads(request.content)
            exa_queries.append((request.headers.get("x-api-key"), body["query"], body["includeDomains"]))
            return httpx.Response(200, json={
                "results": [
                    {"url": "https://t.me/anhalt_chat"},
                    {"url": "https://t.me/+InviteHashShouldBeSkipped"},
                    {"url": "https://t.me/joinchat/AnotherInvite"},
                    {"url": "https://t.me/c/123456/10"},
                    {"url": "https://t.me/s/koethen_news?before=50"},
                    {"url": "https://t.me/koethen_news/42"},
                    {"url": "https://t.me/helper_bot"},
                    {"url": "https://t.me/some_person"},
                    {"url": "https://t.me/broken_link"},
                ]
            })
        if request.url.host == "t.me":
            path = request.url.path.strip("/")
            pages = {
                "anhalt_chat": _profile_html("Anhalt Chat", "841 members, 40 online", "Local<br/>community"),
                "koethen_news": _profile_html("Köthen News", "1 250 subscribers", "City updates"),
                "helper_bot": _profile_html("Helper Bot", "@helper_bot", "A bot", action="Start Bot"),
                "some_person": _profile_html("Alex", "", "Personal bio", action="Send Message"),
                "broken_link": "<html><head><title>Telegram: Contact @broken_link</title></head><body></body></html>",
            }
            return httpx.Response(200, text=pages.get(path, "<html></html>"))
        return httpx.Response(404)

    async def scenario():
        connector = TelegramSearch(Config(_env_file=None, exa_api_key="test-exa-key"))
        await connector._client.aclose()
        connector._client = httpx.AsyncClient(follow_redirects=True, transport=httpx.MockTransport(handler))
        tools = {t.name: t for t in await connector.tools()}
        ctx = _ctx()

        bad_query = (await run_tool(tools, ctx, "search_telegram_groups", {"query": "   "})).response
        bad_kind = (await run_tool(tools, ctx, "search_telegram_groups", {"query": "anhalt", "kind": "dms"})).response
        all_res = (await run_tool(tools, ctx, "search_telegram_groups", {"query": "anhalt", "kind": "all", "limit": 99})).response
        groups_res = (await run_tool(tools, ctx, "search_telegram_groups", {"query": "anhalt", "kind": "groups", "limit": 5})).response
        channels_res = (await run_tool(tools, ctx, "search_telegram_groups", {"query": "anhalt", "kind": "channels", "limit": 5})).response
        await connector.close()
        return bad_query, bad_kind, all_res, groups_res, channels_res

    bad_query, bad_kind, all_res, groups_res, channels_res = asyncio.run(scenario())
    assert "error" in bad_query
    assert "error" in bad_kind
    assert all_res["count"] == 2
    assert [g["username"] for g in all_res["groups"]] == ["@anhalt_chat", "@koethen_news"]
    assert all_res["groups"][0]["type"] == "group"
    assert all_res["groups"][0]["members_count"] == 841
    assert all_res["groups"][0]["online_count"] == 40
    assert all_res["groups"][0]["description"] == "Local\ncommunity"
    assert all_res["groups"][1]["type"] == "channel"
    assert all_res["groups"][1]["members_count"] == 1250
    assert [g["username"] for g in groups_res["groups"]] == ["@anhalt_chat"]
    assert [g["username"] for g in channels_res["groups"]] == ["@koethen_news"]
    assert exa_queries[0] == ("test-exa-key", "anhalt", ["t.me"])


def test_search_telegram_groups_without_exa_key_graceful_fallback():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "telegramchannels.me":
            if request.url.params.get("search") == "python":
                return httpx.Response(200, text='<a href="https://telegramchannels.me/groups/python_chat">Python Chat</a>')
            return httpx.Response(200, text="<html><body>No results</body></html>")
        if request.url.host == "t.me" and request.url.path == "/python_chat":
            return httpx.Response(200, text=_profile_html("Python Chat", "500 members", "Python learners"))
        return httpx.Response(200, text="<html></html>")

    async def scenario():
        connector = TelegramSearch(Config(_env_file=None, exa_api_key="", mcp_servers_config="{}"))
        await connector._client.aclose()
        connector._client = httpx.AsyncClient(follow_redirects=True, transport=httpx.MockTransport(handler))
        tools = {t.name: t for t in await connector.tools()}
        found = (await run_tool(tools, _ctx(), "search_telegram_groups", {"query": "python"})).response
        empty = (await run_tool(tools, _ctx(), "search_telegram_groups", {"query": "zzzz_no_match"})).response
        await connector.close()
        return found, empty

    found, empty = asyncio.run(scenario())
    assert found["count"] == 1 and found["groups"][0]["username"] == "@python_chat"
    assert empty["count"] == 0 and "EXA_API_KEY" in empty["note"]


def test_read_telegram_group_channel_messages_pagination_and_group_without_preview():
    seen_s_requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/durov":
            return httpx.Response(200, text=_profile_html("Pavel Durov", "9 611 990 subscribers", "Founder of Telegram"))
        if path == "/s/durov":
            q = request.url.params.get("q", "")
            before = request.url.params.get("before", "")
            seen_s_requests.append((q, before))
            if before == "20":
                msgs = "".join(
                    _msg_html("durov", i, f"Older post {i}", author="Pavel Durov")
                    for i in range(1, 20)
                )
                return httpx.Response(200, text=_preview_html("durov", msgs))
            if q == "Telegram":
                return httpx.Response(200, text=_preview_html(
                    "durov",
                    _msg_html("durov", 105, "Telegram Mini Apps<br/>are fast", author="Pavel Durov", reply_text="Quoted old text"),
                ))
            msgs = "".join(
                _msg_html("durov", i, "" if i == 25 else f"Post #{i}", author="Pavel Durov", photo=(i == 25))
                for i in range(20, 40)
            )
            return httpx.Response(200, text=_preview_html("durov", msgs))
        if path == "/uaharz":
            return httpx.Response(200, text=_profile_html("HARZ Chat", "151 members, 18 online", "Local group"))
        if path == "/s/uaharz":
            # Regular Telegram groups redirect from /s/<username> to /<username>
            return httpx.Response(302, headers={"Location": "https://t.me/uaharz"})
        if path == "/helper_bot":
            return httpx.Response(200, text=_profile_html("Helper Bot", "@helper_bot", action="Start Bot"))
        return httpx.Response(200, text="<html></html>")

    async def scenario():
        connector = TelegramSearch(Config(_env_file=None, exa_api_key=""))
        await connector._client.aclose()
        connector._client = httpx.AsyncClient(follow_redirects=True, transport=httpx.MockTransport(handler))
        tools = {t.name: t for t in await connector.tools()}
        ctx = _ctx()

        bad_num = (await run_tool(tools, ctx, "read_telegram_group", {"target": "12345"})).response
        bad_inv = (await run_tool(tools, ctx, "read_telegram_group", {"target": "https://t.me/+abc123"})).response
        bad_priv = (await run_tool(tools, ctx, "read_telegram_group", {"target": "https://t.me/c/999/1"})).response
        bad_bot = (await run_tool(tools, ctx, "read_telegram_group", {"target": "@helper_bot"})).response
        missing = (await run_tool(tools, ctx, "read_telegram_group", {"target": "@nonexistent_xyz"})).response

        chan_q = (await run_tool(tools, ctx, "read_telegram_group", {"target": "https://t.me/durov", "query": "Telegram", "limit": 5})).response
        chan_many = (await run_tool(tools, ctx, "read_telegram_group", {"target": "@durov", "limit": 25})).response
        group_no_preview = (await run_tool(tools, ctx, "read_telegram_group", {"target": "t.me/uaharz"})).response

        await connector.close()
        return bad_num, bad_inv, bad_priv, bad_bot, missing, chan_q, chan_many, group_no_preview

    bad_num, bad_inv, bad_priv, bad_bot, missing, chan_q, chan_many, group_no_preview = asyncio.run(scenario())
    assert "error" in bad_num
    assert "error" in bad_inv
    assert "error" in bad_priv
    assert "bot" in bad_bot["error"]
    assert "not found" in missing["error"]

    assert chan_q["messages_available"] is True
    assert chan_q["count"] == 1
    assert chan_q["messages"][0]["id"] == 105
    assert chan_q["messages"][0]["text"] == "Telegram Mini Apps\nare fast"
    assert "Quoted old text" not in chan_q["messages"][0]["text"]
    assert chan_q["messages"][0]["link"] == "https://t.me/durov/105"

    assert chan_many["messages_available"] is True
    assert chan_many["count"] == 25
    assert chan_many["messages"][0]["id"] == 39
    assert chan_many["next_offset_id"] == 15
    assert any(m["id"] == 25 and m["text"] == "[photo]" for m in chan_many["messages"])
    assert ("", "20") in seen_s_requests

    assert group_no_preview["messages_available"] is False
    assert group_no_preview["messages"] == []
    assert group_no_preview["count"] == 0
    assert group_no_preview["group"]["type"] == "group"
    assert group_no_preview["group"]["members_count"] == 151
    assert "without login" in group_no_preview["note"]


def test_telegram_search_handles_network_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async def scenario():
        connector = TelegramSearch(Config(_env_file=None, exa_api_key="test-key"))
        await connector._client.aclose()
        connector._client = httpx.AsyncClient(follow_redirects=True, transport=httpx.MockTransport(handler))
        tools = {t.name: t for t in await connector.tools()}
        res_search = (await run_tool(tools, _ctx(), "search_telegram_groups", {"query": "python"})).response
        res_read = (await run_tool(tools, _ctx(), "read_telegram_group", {"target": "@durov"})).response
        await connector.close()
        return res_search, res_read

    res_search, res_read = asyncio.run(scenario())
    assert "unreachable" in res_search["error"]
    assert "Failed to reach" in res_read["error"]
