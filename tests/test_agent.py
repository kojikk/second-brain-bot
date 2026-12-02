"""Агентский луп: извлечение tool-call, idempotency-инъекция, confirm-пауза, thinking."""
import json

import httpx
import pytest

import agent
from agent import Confirm, Final
from mcp_client import MCPError


def test_extract_tool_call_with_newlines():
    text = 'думаю...\n```tool\n{"tool": "search", "args": {"query": "x"}}\n```'
    tc = agent._extract_tool_call(text)
    assert tc["tool"] == "search"
    assert tc["args"]["query"] == "x"


def test_extract_none_when_no_block():
    assert agent._extract_tool_call("просто финальный ответ") is None


def test_inject_idempotency_only_for_write_tools():
    args = agent._inject_idempotency("create_note", {"path": "a.md"}, "tg:1:2")
    assert args["idempotency_key"].startswith("tg:1:2:")
    # read-инструменты не трогаем
    same = agent._inject_idempotency("search", {"query": "x"}, "tg:1:2")
    assert "idempotency_key" not in same


def test_inject_idempotency_deterministic():
    a = agent._inject_idempotency("create_note", {"path": "a.md"}, "k")
    b = agent._inject_idempotency("create_note", {"path": "a.md"}, "k")
    assert a["idempotency_key"] == b["idempotency_key"]


def test_inject_respects_existing_key():
    args = agent._inject_idempotency("create_note", {"path": "a.md", "idempotency_key": "mine"}, "k")
    assert args["idempotency_key"] == "mine"


def test_tools_description_marks_required():
    tools = [{
        "name": "create_note",
        "description": "make note",
        "inputSchema": {"properties": {"path": {}, "content": {}}, "required": ["path"]},
    }]
    desc = agent._tools_description(tools)
    assert "path*" in desc and "content?" in desc


# --- _extract_thinking ---

def test_extract_thinking_none():
    thinking, clean = agent._extract_thinking("просто текст без блоков")
    assert thinking == ""
    assert clean == "просто текст без блоков"


def test_extract_thinking_present():
    raw = "<thinking>я думаю над этим</thinking>\nФинальный ответ."
    thinking, clean = agent._extract_thinking(raw)
    assert thinking == "я думаю над этим"
    assert clean == "Финальный ответ."


def test_extract_thinking_multiblock():
    raw = "<thinking>часть 1</thinking>\n```tool\n{}\n```\n<thinking>часть 2</thinking>\nОтвет."
    thinking, clean = agent._extract_thinking(raw)
    assert "часть 1" in thinking and "часть 2" in thinking
    assert "<thinking>" not in clean


def test_extract_thinking_multiline():
    raw = "<thinking>\nстрока 1\nстрока 2\n</thinking>\nОтвет"
    thinking, clean = agent._extract_thinking(raw)
    assert "строка 1" in thinking
    assert clean == "Ответ"


# --- decide_model: NVIDIA-роутер, основная / reasoning ---

def test_decide_model_default_is_base():
    assert agent.decide_model("запиши мысль про кофе") == agent.NVIDIA_MAIN_MODEL


def test_decide_model_triggers_thinking():
    assert agent.decide_model("проанализируй мой план") == agent.NVIDIA_THINKING_MODEL


def test_decide_model_force_thinking():
    assert agent.decide_model("привет", force_thinking=True) == agent.NVIDIA_THINKING_MODEL


def test_no_apinet_left_in_agent_namespace():
    """apinet снос полный: старых имён в модуле нет."""
    assert not any(name.startswith("CLAUDE_") for name in dir(agent)), \
        "agent ещё ссылается на CLAUDE_*"


def test_graph_upsert_gets_idempotency():
    args = agent._inject_idempotency("graph_upsert", {"edges": []}, "tg:1:2")
    assert args["idempotency_key"].startswith("tg:1:2:")


@pytest.mark.asyncio
async def test_build_seed_hides_graph_export():
    tools = [
        {"name": "search", "description": "", "inputSchema": {}},
        {"name": "graph_export", "description": "", "inputSchema": {}},
    ]
    seed = await agent.build_seed("мозг", "2026-06-12", tools, "привет")
    assert "graph_export" not in seed[0]["content"]
    assert "search" in seed[0]["content"]


@pytest.mark.asyncio
async def test_build_seed_with_history_and_prefetch():
    """История — перед сообщением; префетч — после, как настоящие tool-шаги."""
    seed = await agent.build_seed(
        "мозг", "2026-06-12", [], "посоветуй фильм",
        history=[{"role": "user", "content": "люблю нуар"},
                 {"role": "assistant", "content": "учту"}],
        prefetch=[("read_hot", {}, "ГОРЯЧЕЕ: проект Медиа"),
                  ("graph_query", {"question": "посоветуй фильм"}, "Медиа.md — предпочтения")],
    )
    roles = [m["role"] for m in seed]
    assert roles == ["system", "user", "assistant", "user", "assistant", "user",
                     "assistant", "user"]
    assert "(из недавнего диалога) люблю нуар" in seed[1]["content"]
    assert seed[3]["content"] == "посоветуй фильм"            # текущее сообщение
    assert '"tool": "read_hot"' in seed[4]["content"]
    assert seed[5]["content"].startswith("[tool result] ГОРЯЧЕЕ")
    assert "Медиа.md" in seed[7]["content"]                   # результат graph_query


@pytest.mark.asyncio
async def test_prefetch_satisfies_vault_guard(monkeypatch):
    """С префетчем used_tool=True с порога — [vault-check] не дёргается зря."""
    calls = []

    async def fake_complete(messages, model, request_type):
        calls.append(1)
        return "", "Отвечаю с учётом вольта из префетча."
    monkeypatch.setattr(agent, "_complete", fake_complete)

    seed = await agent.build_seed("мозг", "2026-06-12", [], "вопрос",
                                  prefetch=[("read_hot", {}, "контекст")])
    out = await agent.run_loop(_FakeMCP(), seed, "m", "k", "capture")
    assert isinstance(out, Final)
    assert len(calls) == 1   # без пуша и второго захода


@pytest.mark.asyncio
async def test_complete_reads_reasoning_content(monkeypatch):
    """Reasoning-модель кладёт размышления в message.reasoning_content — не теряем."""
    from types import SimpleNamespace

    fake_resp = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content="Париж.", reasoning_content="думаю про столицы\n"))])

    class _FakeCompletions:
        async def create(self, **kw):
            return fake_resp

    monkeypatch.setattr(agent, "_client", lambda: SimpleNamespace(
        chat=SimpleNamespace(completions=_FakeCompletions())))
    monkeypatch.setattr(agent.usage_tracker, "record_completion",
                        lambda *a, **kw: None)

    thinking, clean = await agent._complete(
        [{"role": "user", "content": "столица Франции?"}],
        agent.NVIDIA_THINKING_MODEL, "capture")
    assert thinking == "думаю про столицы"
    assert clean == "Париж."


# --- RPM-пейсер и таймауты ---

@pytest.mark.asyncio
async def test_rpm_limiter_paces_and_caps_wait(monkeypatch):
    """Пейсер выдерживает интервал; при переполненном бакете — LLMUnavailable."""
    from agent import LLMUnavailable, _RateLimiter

    slept = []
    real_sleep = agent.asyncio.sleep
    monkeypatch.setattr(agent.asyncio, "sleep",
                        lambda s: slept.append(s) or real_sleep(0))

    lim = _RateLimiter(rpm=6000)          # интервал 0.01с
    await lim.acquire()                   # первый — без паузы
    await lim.acquire()                   # второй — пауза ~0.01
    assert slept and slept[0] > 0

    monkeypatch.setattr(agent, "_RPM_MAX_WAIT_SEC", 0.0001)
    tiny = _RateLimiter(rpm=1)            # интервал 60с > лимита паузы
    await tiny.acquire()
    with pytest.raises(LLMUnavailable):
        await tiny.acquire()


@pytest.mark.asyncio
async def test_complete_uses_thinking_timeout(monkeypatch):
    """Reasoning-модель получает увеличенный таймаут, основная — обычный."""
    from types import SimpleNamespace
    seen = {}

    class _Completions:
        async def create(self, **kw):
            seen.update(kw)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content="ок", reasoning_content=""))])

    monkeypatch.setattr(agent, "_client", lambda: SimpleNamespace(
        chat=SimpleNamespace(completions=_Completions())))
    monkeypatch.setattr(agent.usage_tracker, "record_completion",
                        lambda *a, **kw: None)
    monkeypatch.setattr(agent, "acquire_llm_slot", _noop)

    await agent._complete([{"role": "user", "content": "x"}],
                          agent.NVIDIA_THINKING_MODEL, "capture")
    assert seen["timeout"] == agent.LLM_TIMEOUT_THINKING_SEC
    await agent._complete([{"role": "user", "content": "x"}],
                          agent.NVIDIA_MAIN_MODEL, "capture")
    assert seen["timeout"] == agent.LLM_TIMEOUT_SEC


async def _noop():
    return None


class _FakeMCP:
    def __init__(self):
        self.calls = []

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        if args.get("confirm") is False:
            return "DRY-RUN (soft_delete). Nothing changed."
        if args.get("confirm") is True:
            return "moved to .trash"
        return "ok"


@pytest.mark.asyncio
async def test_loop_final_answer(monkeypatch):
    async def fake_complete(messages, model, request_type):
        return "", "Готово, разложил."
    monkeypatch.setattr(agent, "_complete", fake_complete)

    out = await agent.run_loop(_FakeMCP(), [{"role": "user", "content": "hi"}],
                               "m", "k", "capture")
    assert isinstance(out, Final)
    assert "Готово" in out.text
    assert out.thinking == ""


@pytest.mark.asyncio
async def test_loop_thinking_forwarded_to_final(monkeypatch):
    """thinking из финального шага пробрасывается в Final.thinking."""
    async def fake_complete(messages, model, request_type):
        return "рассуждение модели", "Финальный ответ пользователю."
    monkeypatch.setattr(agent, "_complete", fake_complete)

    out = await agent.run_loop(_FakeMCP(), [{"role": "user", "content": "hi"}],
                               "m", "k", "capture")
    assert isinstance(out, Final)
    assert out.thinking == "рассуждение модели"
    assert "Финальный ответ" in out.text


@pytest.mark.asyncio
async def test_loop_thinking_discarded_for_tool_steps(monkeypatch):
    """thinking промежуточных шагов не попадает в финальный Final."""
    step = [0]

    async def fake_complete(messages, model, request_type):
        step[0] += 1
        if step[0] == 1:
            # Промежуточный шаг: есть thinking + tool-блок
            return "промежуточное размышление", '```tool\n{"tool": "search", "args": {"query": "x"}}\n```'
        # Финальный шаг: другое thinking + текст
        return "финальное размышление", "Вот результат."
    monkeypatch.setattr(agent, "_complete", fake_complete)

    out = await agent.run_loop(_FakeMCP(), [{"role": "user", "content": "найди x"}],
                               "m", "k", "capture")
    assert isinstance(out, Final)
    assert out.thinking == "финальное размышление"
    assert "промежуточное" not in out.thinking


@pytest.mark.asyncio
async def test_loop_pauses_on_structural_confirm(monkeypatch):
    replies = iter([
        ("", '```tool\n{"tool": "soft_delete", "args": {"path": "x.md", "confirm": true}}\n```'),
    ])

    async def fake_complete(messages, model, request_type):
        return next(replies)
    monkeypatch.setattr(agent, "_complete", fake_complete)

    mcp = _FakeMCP()
    out = await agent.run_loop(mcp, [{"role": "user", "content": "удали x"}],
                               "m", "k", "capture")
    assert isinstance(out, Confirm)
    assert "DRY-RUN" in out.plan_text
    assert out.pending_tool["tool"] == "soft_delete"
    # дешёвая защита: применения (confirm=true) на паузе ещё НЕ было
    assert all(a.get("confirm") is not True for _, a in mcp.calls)


@pytest.mark.asyncio
async def test_resume_applies_when_approved(monkeypatch):
    async def fake_complete(messages, model, request_type):
        return "", "Удалил, перенёс в .trash."
    monkeypatch.setattr(agent, "_complete", fake_complete)

    mcp = _FakeMCP()
    out = await agent.resume_after_confirm(
        mcp, [{"role": "user", "content": "удали x"}],
        {"tool": "soft_delete", "args": {"path": "x.md", "confirm": True}},
        approved=True, model="m", item_key="k", request_type="capture",
    )
    assert isinstance(out, Final)
    assert any(a.get("confirm") is True for _, a in mcp.calls)


@pytest.mark.asyncio
async def test_resume_skips_when_declined(monkeypatch):
    async def fake_complete(messages, model, request_type):
        return "", "Окей, отменил."
    monkeypatch.setattr(agent, "_complete", fake_complete)

    mcp = _FakeMCP()
    out = await agent.resume_after_confirm(
        mcp, [{"role": "user", "content": "удали x"}],
        {"tool": "soft_delete", "args": {"path": "x.md", "confirm": True}},
        approved=False, model="m", item_key="k", request_type="capture",
    )
    assert isinstance(out, Final)
    # при отказе структурный инструмент НЕ вызывался вовсе
    assert mcp.calls == []


@pytest.mark.asyncio
async def test_loop_nudges_when_no_vault_consult(monkeypatch):
    """Финал без единого инструмента → один пуш «сверься с вольтом» → инструмент → финал."""
    step = [0]

    async def fake_complete(messages, model, request_type):
        step[0] += 1
        if step[0] == 1:
            return "", "Отвечаю из головы, не глядя в вольт."
        if step[0] == 2:
            # после пуша модель одумалась и пошла в вольт
            assert any(str(m.get("content", "")).startswith("[vault-check]")
                       for m in messages)
            return "", '```tool\n{"tool": "graph_query", "args": {"question": "x"}}\n```'
        return "", "Теперь отвечаю по вольту."
    monkeypatch.setattr(agent, "_complete", fake_complete)

    mcp = _FakeMCP()
    out = await agent.run_loop(mcp, [{"role": "user", "content": "что у меня по X?"}],
                               "m", "k", "capture")
    assert isinstance(out, Final)
    assert "по вольту" in out.text
    assert ("graph_query", {"question": "x"}) in [(n, a) for n, a in mcp.calls]


@pytest.mark.asyncio
async def test_loop_nudges_only_once(monkeypatch):
    """Если модель упорно финалит без инструментов — второй финал отдаём как есть."""
    async def fake_complete(messages, model, request_type):
        return "", "Упорно отвечаю без вольта."
    monkeypatch.setattr(agent, "_complete", fake_complete)

    out = await agent.run_loop(_FakeMCP(), [{"role": "user", "content": "hi"}],
                               "m", "k", "capture")
    assert isinstance(out, Final)
    assert "Упорно" in out.text


@pytest.mark.asyncio
async def test_loop_graceful_summary_on_exhaustion(monkeypatch):
    """Упор в лимит шагов → не пустая отписка, а итоговый текст от модели."""
    monkeypatch.setattr(agent, "MAX_STEPS", 3)

    async def fake_complete(messages, model, request_type):
        # Финальная суммаризация (после исчерпания) — без tool-блока.
        if any("Достигнут лимит шагов" in str(m.get("content", "")) for m in messages):
            return "", "Разложил часть сырья, осталось починить ссылки."
        # Иначе бесконечно зовём инструмент, чтобы выработать бюджет шагов.
        return "", '```tool\n{"tool": "search", "args": {"query": "x"}}\n```'
    monkeypatch.setattr(agent, "_complete", fake_complete)

    out = await agent.run_loop(_FakeMCP(), [{"role": "user", "content": "наведи порядок"}],
                               "m", "k", "capture")
    assert isinstance(out, Final)
    assert "осталось починить ссылки" in out.text


class _NotFoundMCP:
    """MCP, отклоняющий выдуманное имя инструмента (репро 2026-06-12)."""

    def __init__(self):
        self.calls = []

    async def call_tool(self, name, args):
        self.calls.append((name, args))
        if name == "create_file":
            raise MCPError("MCP error -32602: Tool create_file not found")
        return "ok"

    async def list_tools(self):
        return [{"name": "create_note"}, {"name": "move"}, {"name": "search"}]


@pytest.mark.asyncio
async def test_loop_tool_not_found_appends_real_names(monkeypatch):
    """«not found» не обрывает луп, а возвращает модели список настоящих имён."""
    replies = iter([
        ("", '```tool\n{"tool": "create_file", "args": {"path": "x.md"}}\n```'),
        ("", "Готово."),
    ])

    async def fake_complete(messages, model, request_type):
        return next(replies)
    monkeypatch.setattr(agent, "_complete", fake_complete)

    messages = [{"role": "user", "content": "создай заметку"}]
    out = await agent.run_loop(_NotFoundMCP(), messages, "m", "k", "capture")
    assert isinstance(out, Final)
    hints = [m for m in messages
             if m["role"] == "user" and "Доступные инструменты" in str(m["content"])]
    assert hints, "подсказка со списком инструментов не добавлена"
    assert "create_note" in hints[0]["content"]


@pytest.mark.asyncio
async def test_edit_note_executes_without_user_confirm(monkeypatch):
    """edit_note — не структурный: исполняется сразу, без Telegram-confirm."""
    replies = iter([
        ("", '```tool\n{"tool": "edit_note", "args": {"path": "x.md", "confirm": true}}\n```'),
        ("", "Поправил."),
    ])

    async def fake_complete(messages, model, request_type):
        return next(replies)
    monkeypatch.setattr(agent, "_complete", fake_complete)

    mcp = _FakeMCP()
    out = await agent.run_loop(mcp, [{"role": "user", "content": "поправь x"}],
                               "m", "k", "capture")
    assert isinstance(out, Final)
    assert ("edit_note" in [n for n, _ in mcp.calls])
    assert any(n == "edit_note" and a.get("confirm") is True for n, a in mcp.calls)


# --- обрезка результатов тулов (промпт не растёт квадратично) ---

class _FatMCP:
    """Тул, возвращающий огромный результат (read_file/search в худшем случае)."""

    async def call_tool(self, name, args):
        return "я" * 10_000

    async def list_tools(self):
        return [{"name": "read_file"}]


@pytest.mark.asyncio
async def test_loop_caps_oversized_tool_result(monkeypatch):
    monkeypatch.setattr(agent, "TOOL_RESULT_MAX_CHARS", 100)

    async def fake_complete(messages, model, request_type):
        if any("[tool result]" in str(m.get("content", "")) for m in messages):
            return "", "Готово, прочитал."
        return "", '```tool\n{"tool": "read_file", "args": {"path": "big.md"}}\n```'
    monkeypatch.setattr(agent, "_complete", fake_complete)

    messages = [{"role": "user", "content": "прочитай big.md"}]
    out = await agent.run_loop(_FatMCP(), messages, "m", "k", "capture")
    assert isinstance(out, Final)
    results = [m["content"] for m in messages
               if str(m.get("content", "")).startswith("[tool result]")]
    assert results, "результат тула не попал в историю"
    assert "результат обрезан рантаймом" in results[0]
    assert len(results[0]) < 200           # 100 символов + префикс + метка


# --- классификация ошибок провайдера ---

def _client_raising(exc):
    from types import SimpleNamespace

    class _Completions:
        async def create(self, **kw):
            raise exc

    return lambda: SimpleNamespace(chat=SimpleNamespace(completions=_Completions()))


def _http_response(status: int):
    import httpx
    return httpx.Response(status_code=status,
                          request=httpx.Request("POST", "https://example.invalid/v1"))


def _status_error(status: int, message: str):
    import openai
    return openai.APIStatusError(message, response=_http_response(status), body=None)


@pytest.mark.asyncio
async def test_rate_limit_becomes_llm_unavailable(monkeypatch):
    import openai
    from agent import LLMUnavailable

    monkeypatch.setattr(agent, "_client", _client_raising(
        openai.RateLimitError("429 slow down", response=_http_response(429), body=None)))
    with pytest.raises(LLMUnavailable):
        await agent._complete([{"role": "user", "content": "x"}], "m", "capture")


@pytest.mark.asyncio
async def test_quota_403_becomes_llm_unavailable(monkeypatch):
    from agent import LLMUnavailable

    err = _status_error(403, "Error code: 403 - insufficient_user_quota")
    monkeypatch.setattr(agent, "_client", _client_raising(err))
    with pytest.raises(LLMUnavailable):
        await agent._complete([{"role": "user", "content": "x"}], "m", "capture")


@pytest.mark.asyncio
async def test_connection_error_becomes_llm_unavailable(monkeypatch):
    import openai
    from agent import LLMUnavailable

    exc = openai.APIConnectionError(request=httpx.Request("POST", "https://example.invalid"))
    monkeypatch.setattr(agent, "_client", _client_raising(exc))
    with pytest.raises(LLMUnavailable):
        await agent._complete([{"role": "user", "content": "x"}], "m", "capture")


@pytest.mark.asyncio
async def test_bad_key_stays_fatal(monkeypatch):
    """401 (битый ключ) ретрай не лечит — исключение уходит terminally наверх."""
    import openai

    err = openai.AuthenticationError("bad key", response=_http_response(401), body=None)
    monkeypatch.setattr(agent, "_client", _client_raising(err))
    with pytest.raises(openai.AuthenticationError):
        await agent._complete([{"role": "user", "content": "x"}], "m", "capture")
