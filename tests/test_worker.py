"""Тесты worker: дружелюбные тексты ошибок, санитайзер, ретрай провайдера."""
import pytest

import config
import queue_db as q
import worker
from worker import _handle_provider_failure, _safe_error, _user_error_message

# Реальный ответ apinet, который пугал юзера сырым JSON (2026-06-14):
_QUOTA_403 = (
    "Error code: 403 - {'error': {'message': '预扣费额度失败, 用户剩余额度: "
    "＄0.037350, 需要预扣费额度: ＄0.037826', 'type': 'new_api_error', "
    "'param': '', 'code': 'insufficient_user_quota'}}"
)
_BALANCE_402 = "Error code: 402 - Insufficient USD balance"

_BILLING_HINT = "На счету LLM-провайдера закончились средства"


def test_quota_403_insufficient_user_quota_is_friendly():
    """403 insufficient_user_quota → подсказка пополнить, а не сырой JSON."""
    msg = _user_error_message(_QUOTA_403)
    assert _BILLING_HINT in msg
    assert "403" not in msg and "insufficient_user_quota" not in msg


def test_quota_403_matched_by_chinese_phrase():
    """Даже без машинного кода ловим по китайской фразе «предоплатное списание»."""
    assert _BILLING_HINT in _user_error_message("预扣费额度失败")


def test_balance_402_still_friendly():
    """Старый кейс 402 Insufficient USD balance не сломан."""
    assert _BILLING_HINT in _user_error_message(_BALANCE_402)


def test_generic_error_passes_through():
    """Прочие ошибки показываем как есть (с префиксом)."""
    msg = _user_error_message("boom: connection reset")
    assert msg == "Не получилось обработать: boom: connection reset"
    assert _BILLING_HINT not in msg


# --- санитайзер: токены и URL не уходят в чат/логи ---

def test_safe_error_redacts_telegram_url_with_token():
    raw = ("telegram.error.NetworkError: httpx.ConnectError: "
           "POST https://api.telegram.org/bot123456789:AAFakeTokenValue-xYz/sendMessage")
    safe = _safe_error(raw)
    assert "AAFakeTokenValue" not in safe and "123456789" not in safe
    assert "[url]" in safe


def test_safe_error_redacts_provider_keys():
    assert _safe_error("401 bad key: nvapi-abcdefghijklmnopqrstuvwxyz012345") == \
        "401 bad key: [secret]"
    assert "sk-" + "a" * 40 not in _safe_error("key sk-" + "a" * 40)


def test_safe_error_keeps_plain_text():
    assert _safe_error("connection reset by peer") == "connection reset by peer"


# --- ретрай при недоступности провайдера ---

class _FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append(text)


async def _run_provider_failure(monkeypatch, tmp_path, err, attempts_before):
    config.QUEUE_DB_PATH = str(tmp_path / "queue.db")
    q.init_db()
    q.enqueue("k1", 1, 1, "мысль")
    item = dict(q.claim_next())
    attempts = [attempts_before]
    events = []

    monkeypatch.setattr(q, "requeue",
                        lambda i, e: (attempts.__setitem__(0, attempts[0] + 1) or attempts[0]))
    monkeypatch.setattr(q, "mark_error", lambda i, e: events.append("error"))
    monkeypatch.setattr(q, "mark_offline_notified", lambda i: events.append("notified"))
    monkeypatch.setattr(worker, "_backoff", lambda a: 0)
    bot = _FakeBot()
    await _handle_provider_failure(bot, item, err)
    return bot, events, attempts[0]


@pytest.mark.asyncio
async def test_provider_failure_requeues_and_notifies_once(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MAX_PROVIDER_ATTEMPTS", 8)
    bot, events, attempts = await _run_provider_failure(
        monkeypatch, tmp_path, "Error code: 429 - rate limited", 0)
    assert attempts == 1
    assert events == ["notified"]          # один раз уведомили, не каждый ретрай
    assert "повторю автоматически" in bot.sent[0]


@pytest.mark.asyncio
async def test_provider_failure_gives_up_after_limit(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MAX_PROVIDER_ATTEMPTS", 8)
    bot, events, attempts = await _run_provider_failure(
        monkeypatch, tmp_path, "Error code: 429 - rate limited", 8)
    assert "error" in events               # оформили терминальной ошибкой
    assert "попробуй позже" in bot.sent[-1].lower()


@pytest.mark.asyncio
async def test_provider_failure_quota_message_is_friendly(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MAX_PROVIDER_ATTEMPTS", 8)
    bot, events, _ = await _run_provider_failure(
        monkeypatch, tmp_path, _QUOTA_403, 8)
    assert _BILLING_HINT in bot.sent[-1]
