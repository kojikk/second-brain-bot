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


# --- web_search: стек Tavily + Exa + Trafilatura ---

@pytest.mark.asyncio
async def test_bot_tools_registry_three_tools():
    """В реестре три тула поиска: Tavily, Exa, чтение URL."""
    assert set(bot_tools.TOOLS) >= {"web_search", "web_search_semantic", "read_url"}
    desc = bot_tools.describe()
    assert "query*" in desc and "url*" in desc


@pytest.mark.asyncio
async def test_tavily_formats_answer_and_results(monkeypatch):
    import httpx

    fixture = {"answer": "Nemotron — семейство моделей NVIDIA.",
               "results": [
                   {"title": "Тайтл", "url": "https://a.example",
                    "content": "сниппет про модели"},
                   {"title": "Ещё", "url": "https://b.example",
                    "content": "два"},
               ]}

    class _Resp:
        status_code = 200

        def json(self):
            return fixture

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **kw):
            assert url == web_search._TAVILY_URL
            assert kw["json"]["api_key"]
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: _Client())
    monkeypatch.setattr(web_search, "_limiter", web_search._Limiter(10000))
    monkeypatch.setattr(web_search, "TAVILY_API_KEY", "test-key")
    out = await web_search.tavily_search({"query": "nemotron"})
    assert "Короткий ответ: Nemotron" in out
    assert "Тайтл" in out and "https://a.example" in out
    assert "Поиск (2 результатов)" in out


@pytest.mark.asyncio
async def test_exa_formats_semantic_results(monkeypatch):
    import httpx

    fixture = {"results": [
        {"title": "PKM обзор", "url": "https://pkm.example",
         "text": "про личные базы знаний"},
    ]}

    class _Resp:
        status_code = 200

        def json(self):
            return fixture

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None, **kw):
            assert url == web_search._EXA_URL
            assert headers["x-api-key"] == "exa-key"
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: _Client())
    monkeypatch.setattr(web_search, "_limiter", web_search._Limiter(10000))
    monkeypatch.setattr(web_search, "EXA_API_KEY", "exa-key")
    out = await web_search.exa_search({"query": "личные базы знаний"})
    assert "PKM обзор" in out and "https://pkm.example" in out
    assert "Семантический поиск (1 результатов)" in out


@pytest.mark.asyncio
async def test_read_url_extracts_text(monkeypatch):
    """Fetch через httpx, извлечение через trafilatura, с капом символов."""
    import httpx
    import trafilatura

    class _Resp:
        status_code = 200
        text = "<html><article>текст</article></html>"

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: _Client())
    monkeypatch.setattr(trafilatura, "extract",
                        lambda html: "x" * 20000)
    monkeypatch.setattr(web_search, "READ_URL_MAX_CHARS", 1000)
    out = await web_search.read_url({"url": "https://a.example/article"})
    assert out.startswith("xxxx")
    assert "обрезано" in out
    assert len(out) < 1100


@pytest.mark.asyncio
async def test_read_url_http_error(monkeypatch):
    """Не-200 отдаём понятным текстом, не исключением."""
    import httpx

    class _Resp:
        status_code = 403
        text = "blocked"

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: _Client())
    out = await web_search.read_url({"url": "https://a.example/x"})
    assert "403" in out


@pytest.mark.asyncio
async def test_read_url_rejects_non_http(monkeypatch):
    out = await web_search.read_url({"url": "ftp://example.com"})
    assert "http" in out


@pytest.mark.asyncio
async def test_read_url_empty_extraction(monkeypatch):
    import httpx
    import trafilatura

    class _Resp:
        status_code = 200
        text = "<html></html>"

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: _Client())
    monkeypatch.setattr(trafilatura, "extract", lambda html: "")
    out = await web_search.read_url({"url": "https://paywall.example"})
    assert "Paywall" in out or "сниппеты" in out


@pytest.mark.asyncio
async def test_tavily_without_key(monkeypatch):
    monkeypatch.setattr(web_search, "TAVILY_API_KEY", "")
    out = await web_search.tavily_search({"query": "тест"})
    assert "не настроен" in out


@pytest.mark.asyncio
async def test_search_rate_limited_by_provider(monkeypatch):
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

        async def post(self, url, **kw):
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: _Client())
    monkeypatch.setattr(web_search, "_limiter", web_search._Limiter(10000))
    monkeypatch.setattr(web_search, "TAVILY_API_KEY", "test-key")
    assert "лимит" in await web_search.tavily_search({"query": "тест"})