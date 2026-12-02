"""Этап 4: rich messages, bot-local tools, web_search."""
import pytest

import agent
import bot_tools
import tg_api
import web_search
import worker


# --- tg_api: сборка вызова и ошибки ---

@pytest.mark.asyncio
async def test_send_rich_message_payload(monkeypatch):
    seen = {}

    async def fake_call(method, payload):
        seen.update({"method": method, "payload": payload})
        return {"message_id": 1}

    monkeypatch.setattr(tg_api, "_call", fake_call)
    await tg_api.send_rich_message(42, "# Заголовок\n- пункт")
    assert seen["method"] == "sendRichMessage"
    payload = seen["payload"]
    assert payload["chat_id"] == 42
    assert "Заголовок" in payload["rich_message"]["markdown"]
    assert "reply_markup" not in payload            # None не шлём


@pytest.mark.asyncio
async def test_send_rich_message_raises_on_error(monkeypatch):
    async def fake_call(method, payload):
        raise RuntimeError("sendRichMessage: Bad Request")

    monkeypatch.setattr(tg_api, "_call", fake_call)
    with pytest.raises(RuntimeError):
        await tg_api.send_rich_message(42, "текст")


# --- worker._send: rich сначала, HTML-фолбэк при ошибке ---

class _FakeBot:
    def __init__(self):
        self.sent = []
        self.fail_html = False

    async def send_message(self, chat_id, text, **kw):
        if kw.get("parse_mode") and self.fail_html:
            raise RuntimeError("html rejected")
        self.sent.append((chat_id, text, kw))


@pytest.mark.asyncio
async def test_send_uses_rich_first(monkeypatch):
    used = []

    async def fake_rich(chat_id, markdown, reply_markup=None):
        used.append(markdown)
        return {"message_id": 1}

    monkeypatch.setattr(tg_api, "send_rich_message", fake_rich)
    bot = _FakeBot()
    await worker._send(bot, 1, "**Ответ**")
    assert used and "**Ответ**" in used[0]
    assert bot.sent == []                     # HTML-путь не задействован


@pytest.mark.asyncio
async def test_send_falls_back_to_html_on_rich_error(monkeypatch):
    async def boom(chat_id, markdown, reply_markup=None):
        raise RuntimeError("rich failed")

    monkeypatch.setattr(tg_api, "send_rich_message", boom)
    bot = _FakeBot()
    await worker._send(bot, 1, "**Ответ**")
    assert bot.sent and "<b>Ответ</b>" in bot.sent[0][1]


def test_to_rich_markdown_wraps_thinking_in_details():
    out = worker._to_rich_markdown("ответ", "цепочка мыслей")
    assert "<details><summary>Размышление</summary>" in out
    assert "цепочка мыслей" in out
    assert out.endswith("ответ")


def test_to_rich_markdown_escapes_thinking_html():
    out = worker._to_rich_markdown("ответ", "<script>alert(1)</script>")
    assert "<script>" not in out          # сырой теск не проходит в разметку
    assert "alert(1)" in out                     # сам текст сохранён


# --- bot_tools: реестр и диспетч ---

def test_bot_tools_registry_has_web_search():
    assert "web_search" in bot_tools.TOOLS
    desc = bot_tools.describe()
    assert "web_search" in desc and "query*" in desc


@pytest.mark.asyncio
async def test_unknown_tool_not_local(monkeypatch):
    """Нелокальное имя уходит к MCP: реестр его не перехватывает."""
    assert "search" not in bot_tools.TOOLS
    assert "create_note" not in bot_tools.TOOLS


@pytest.mark.asyncio
async def test_run_loop_executes_local_tool(monkeypatch):
    """web_search в лупe исполняется реестром, не MCP; usage не инжектится."""
    import queue_db as q  # noqa: F401 — тёплый импорт не нужен, но ок

    mcp_calls = []

    class _MCP:
        async def call_tool(self, name, args):
            mcp_calls.append(name)
            return "mcp result"

        async def list_tools(self):
            return []

    async def fake_handler(args):
        return "1. Заголовок\n   https://example.com\n   сниппет"

    monkeypatch.setitem(bot_tools.TOOLS, "web_search",
                        bot_tools.BotTool("web_search", "desc", {}, fake_handler))
    replies = iter([
        ("", '```tool\n{"tool": "web_search", "args": {"query": "погода"}}\n```'),
        ("", "Сегодня ясно, источник: example.com"),
    ])

    async def fake_complete(messages, model, request_type):
        return next(replies)
    monkeypatch.setattr(agent, "_complete", fake_complete)

    out = await agent.run_loop(_MCP(), [{"role": "user", "content": "найди погоду"}],
                               "m", "k", "capture")
    assert isinstance(out, agent.Final)
    assert mcp_calls == []                    # MCP не тронут
    assert "example.com" in out.text


# --- web_search: парсинг, сухой ключ, лимитер ---

@pytest.mark.asyncio
async def test_web_search_formats_results(monkeypatch):
    import httpx

    fixture = {"web": {"results": [
        {"title": "Тайтл", "url": "https://a.example", "description": "сниппет"},
        {"title": "Ещё", "url": "https://b.example", "description": "два"},
    ]}}

    class _Resp:
        status_code = 200
        def json(self):
            return fixture

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: _Client())
    monkeypatch.setattr(web_search, "_limiter", web_search._Limiter(10000))
    monkeypatch.setattr(web_search, "BRAVE_API_KEY", "test-key")
    out = await web_search.web_search({"query": "тест"})
    assert "Тайтл" in out and "https://a.example" in out and "сниппет" in out
    assert "Результаты поиска (2)" in out


@pytest.mark.asyncio
async def test_web_search_without_key(monkeypatch):
    monkeypatch.setattr(web_search, "BRAVE_API_KEY", "")
    out = await web_search.web_search({"query": "тест"})
    assert "не настроен" in out


@pytest.mark.asyncio
async def test_web_search_rate_limited(monkeypatch):
    import httpx

    class _Resp:
        status_code = 429
        def json(self):
            return {}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: _Client())
    monkeypatch.setattr(web_search, "_limiter", web_search._Limiter(10000))
    monkeypatch.setattr(web_search, "BRAVE_API_KEY", "test-key")
    assert "лимит" in await web_search.web_search({"query": "тест"})