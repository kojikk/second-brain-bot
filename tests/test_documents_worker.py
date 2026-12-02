"""Воркер: элемент с вложением проходит parse → агентный луп."""
import json

import pytest

import agent
import queue_db as q
import worker


class _FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append(text)


class _FakeBrain:
    async def get(self):
        return "мозг"


class _FakeMCP:
    async def list_tools(self):
        return [{"name": "search", "description": "", "inputSchema": {}}]

    async def call_tool(self, name, args):
        return "ok"


@pytest.mark.asyncio
async def test_attachment_item_is_parsed_then_looped(monkeypatch, tmp_path):
    """Непустой attachment → parse_document → mark_parsed → run_loop с feed."""
    import documents

    config_mod = __import__("config")
    config_mod.QUEUE_DB_PATH = str(tmp_path / "q.db")
    q.init_db()
    att = {"path": str(tmp_path / "a.pdf"), "filename": "a.pdf",
           "mime": "application/pdf", "size": 3, "parsed": False}
    (tmp_path / "a.pdf").write_bytes(b"%PDF")
    item_id, _ = q.enqueue("k1", 1, 1, "(вложение a.pdf)", attachment=att)

    async def fake_parse(data, filename, mime):
        return "Кофе 200 руб\nИтого 123 руб\nСдача 77 руб", {"pages": 1, "truncated": False}
    monkeypatch.setattr(documents, "parse_document", fake_parse)

    seen = {}
    async def fake_run_loop(mcp, seed, model, item_key, request_type):
        seen["text"] = next(
            m["content"] for m in seed
            if m["role"] == "user"
            and not str(m["content"]).startswith("[tool result]")
            and "(из недавнего диалога)" not in str(m["content"]))
        from agent import Final
        return Final("готово")
    monkeypatch.setattr(agent, "run_loop", fake_run_loop)

    item = q.get_item(item_id)
    await worker._parse_attachment_if_needed(item)
    refreshed = q.get_item(item_id)
    assert "Итого 123 руб" in refreshed["text"]
    assert json.loads(refreshed["attachment"])["parsed"] is True

    bot = _FakeBot()
    mcp = _FakeMCP()
    monkeypatch.setattr(q, "get_item", lambda i: refreshed)
    await worker._process(bot, mcp, _FakeBrain(), refreshed, is_resume=False)
    assert seen["text"] == refreshed["text"]      # луп получил распознанный текст
    assert bot.sent and "готово" in bot.sent[0]


@pytest.mark.asyncio
async def test_already_parsed_item_is_not_reparsed(monkeypatch, tmp_path):
    """parsed=True → parse_document не вызывается (рестарт посреди обработки)."""
    import documents

    config_mod = __import__("config")
    config_mod.QUEUE_DB_PATH = str(tmp_path / "q.db")
    q.init_db()
    att = {"path": "/x", "parsed": True}
    item_id, _ = q.enqueue("k1", 1, 1, "уже распознано", attachment=att)

    called = []
    async def fake_parse(*a, **kw):
        called.append(1)
        return "", {}
    monkeypatch.setattr(documents, "parse_document", fake_parse)

    await worker._parse_attachment_if_needed(q.get_item(item_id))
    assert called == []
    assert q.get_item(item_id)["text"] == "уже распознано"


@pytest.mark.asyncio
async def test_parse_failure_raises_for_terminal_error(monkeypatch, tmp_path):
    """Ошибка parse бросается наверх — run_worker переводит элемент в error."""
    import documents

    config_mod = __import__("config")
    config_mod.QUEUE_DB_PATH = str(tmp_path / "q.db")
    q.init_db()
    doc = tmp_path / "x.pdf"
    doc.write_bytes(b"%PDF")
    att = {"path": str(doc), "filename": "x.pdf", "mime": "application/pdf",
           "parsed": False}
    item_id, _ = q.enqueue("k1", 1, 1, "(вложение)", attachment=att)

    async def boom(*a, **kw):
        raise RuntimeError("parse HTTP 422")
    monkeypatch.setattr(documents, "parse_document", boom)

    with pytest.raises(RuntimeError, match="parse HTTP 422"):
        await worker._parse_attachment_if_needed(q.get_item(item_id))