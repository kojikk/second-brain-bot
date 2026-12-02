"""
Асинхронный воркер — сердце надёжности.

Тянет элементы durable-очереди и прогоняет агентский луп. Живёт в том же
event-loop, что и Telegram-бот (PTB), поэтому может слать сообщения напрямую.

Гарантии:
  * at-least-once: элемент помечается done только после успешного финала;
  * толерантность к офлайну Desktop: MCPUnavailable → requeue с экспоненциальным
    бэкоффом; пользователю один раз сообщаем «сохранено, разложу позже»;
  * human-in-the-loop: Confirm-исход → элемент в awaiting_confirm + план с
    кнопками в Telegram; продолжение — при статусе resume.
"""
import asyncio
import html as html_module
import json
import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode

import agent
import config
import queue_db as q
from agent import Confirm, Final, LLMUnavailable
from brain import Brain
from config import (
    MCP_RETRY_BASE_SEC, MCP_RETRY_MAX_SEC, TIMEZONE, WORKER_POLL_SEC,
)
from mcp_client import MCPClient, MCPError, MCPUnavailable
import tg_api
from tg_render import to_telegram_html

logger = logging.getLogger(__name__)

_THINKING_MAX_LEN = 3000

# Текст ошибки уходит пользователю в чат и в БД/логи — вычищаем URL (токен бота
# живёт в пути api.telegram.org) и токено-подобные строки любого провайдера.
_URL_RE = re.compile(r"https?://\S+")
_SECRET_RE = re.compile(
    r"(?:bot)?\d{6,}:[A-Za-z0-9_-]{20,}"      # telegram-токен 123456:AA...
    r"|\b(?:nvapi|sk|pk)-[A-Za-z0-9_-]{16,}"   # ключи провайдеров
    r"|\b[A-Za-z0-9_-]{48,}"                   # прочие длинные ключи
)


def _safe_error(text: str) -> str:
    """Санитайзер текста ошибки: без URL и токенов."""
    text = _URL_RE.sub("[url]", str(text))
    return _SECRET_RE.sub("[secret]", text)


def _today() -> str:
    return datetime.now(ZoneInfo(TIMEZONE)).date().isoformat()


def _backoff(attempts: int) -> float:
    return min(MCP_RETRY_BASE_SEC * (2 ** max(0, attempts - 1)), MCP_RETRY_MAX_SEC)


def _user_error_message(err: str) -> str:
    """Перевести исключение в дружелюбный текст для пользователя.

    Частый кейс — у провайдера кончились средства: это не баг, а пустой баланс.
    Не пугаем сырым JSON, а подсказываем пополнить. Провайдер отдаёт это двумя
    способами: 402 «Insufficient USD balance» и 403 insufficient_user_quota
    (не прошло предоплатное списание, текст на китайском «预扣费额度失败»).
    Матчим по машинному коду/подстрокам, language-independent.
    """
    err = _safe_error(err)
    low = err.lower()
    if (("insufficient" in low and "balance" in low)
            or "insufficient_user_quota" in low
            or "预扣费额度" in err
            or "402" in err):
        return ("На счету LLM-провайдера закончились средства — пополни, "
                "и я продолжу обработку.")
    return f"Не получилось обработать: {err}"


def _build_message(thinking: str, md: str) -> str:
    """Собрать HTML-сообщение: expandable blockquote с thinking (если есть) + ответ."""
    answer_html = to_telegram_html(md)
    if not thinking:
        return answer_html
    if len(thinking) > _THINKING_MAX_LEN:
        thinking = thinking[:_THINKING_MAX_LEN] + "\n…[обрезано]"
    thinking_html = f"<blockquote expandable><i>Размышление</i>\n\n{html_module.escape(thinking)}</blockquote>\n\n"
    return thinking_html + answer_html


async def _send(bot, chat_id: int, md: str, thinking: str = "") -> None:
    """Отправить ответ агента: rich-сообщение → HTML → plain.

    Rich (Bot API 10.1): markdown как есть + размышления в <details>.
    Любая ошибка rich — на проверенный HTML-путь, затем plain.
    """
    if config.TG_RICH:
        try:
            await tg_api.send_rich_message(chat_id, _to_rich_markdown(md, thinking))
            return
        except Exception as e:
            logger.warning("rich send failed, HTML fallback: %s", e)
    html = _build_message(thinking, md)
    try:
        await bot.send_message(
            chat_id, html,
            parse_mode=ParseMode.HTML, disable_web_page_preview=True,
        )
    except Exception as e:
        logger.warning("send HTML failed, plain fallback: %s", e)
        try:
            await bot.send_message(chat_id, md, disable_web_page_preview=True)
        except Exception as e2:
            logger.error("send failed entirely: %s", e2)


def _to_rich_markdown(md: str, thinking: str) -> str:
    """Размышления — в раскрываемый <details> (GFM-расширение rich-разметки)."""
    if not thinking:
        return md
    escaped = html_module.escape(thinking[:_THINKING_MAX_LEN], quote=False)
    if len(thinking) > _THINKING_MAX_LEN:
        escaped += "\n\n…[обрезано]"
    return f"<details><summary>Размышление</summary>\n\n{escaped}\n\n</details>\n\n{md}"


def _confirm_kb(item_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("Подтвердить", callback_data=f"cy:{item_id}"),
        InlineKeyboardButton("Отмена", callback_data=f"cn:{item_id}"),
    ]])


_RETRY_GAVE_UP = ("\n\nСообщение осталось в ошибках — попробуй позже "
                  "или напиши ещё раз.")


async def _handle_provider_failure(bot, item, err: str) -> None:
    """Провайдер LLM недоступен (сеть/429/5xx/квота): элемент назад в очередь.

    До MAX_PROVIDER_ATTEMPTS ретраим с бэкоффом и уведомляем пользователя
    один раз; после — оформляем терминальной ошибкой с понятным текстом.
    """
    safe = _safe_error(err)
    attempts = q.requeue(item["id"], safe)
    if attempts >= config.MAX_PROVIDER_ATTEMPTS:
        q.mark_error(item["id"], safe)
        await _send(bot, item["chat_id"], _user_error_message(err) + _RETRY_GAVE_UP)
        return
    if not item["offline_notified"]:
        await _send(
            bot, item["chat_id"],
            "Провайдер сейчас недоступен — сообщение в очереди, "
            "повторю автоматически.",
        )
        q.mark_offline_notified(item["id"])
    await asyncio.sleep(_backoff(attempts))


async def _handle_outcome(bot, item, outcome) -> None:
    chat_id = item["chat_id"]
    if isinstance(outcome, Final):
        await _send(bot, chat_id, outcome.text, thinking=outcome.thinking)
        q.mark_done(item["id"])
        # Диалоговая память — одной парой и только на финале (не плодим
        # дубли при ретраях/конфирмах).
        q.log_dialog(chat_id, "user", item["text"])
        q.log_dialog(chat_id, "assistant", outcome.text)
    elif isinstance(outcome, Confirm):
        q.suspend_for_confirm(
            item["id"],
            json.dumps(outcome.messages, ensure_ascii=False),
            json.dumps(outcome.pending_tool, ensure_ascii=False),
        )
        plan = to_telegram_html(
            f"**Нужно подтверждение**\n\n{outcome.plan_text}"
        )
        await bot.send_message(
            chat_id, plan, parse_mode=ParseMode.HTML,
            reply_markup=_confirm_kb(item["id"]), disable_web_page_preview=True,
        )


# Стартовая сверка с вольтом, которую рантайм делает САМ до первого шага
# модели. Урок живого репро: модель может просто заявить «в вольте пусто»,
# не сходив туда, — поэтому контекст вольта кладём в seed механически.
_PREFETCH_RESULT_CAP = 4000


async def _prefetch_vault(mcp: MCPClient, user_text: str) -> list[tuple[str, dict, str]]:
    """read_hot + graph_query по сообщению. MCPUnavailable пробрасывается (реквью)."""
    out = []
    for name, args in (("read_hot", {}),
                       ("graph_query", {"question": user_text[:300]})):
        try:
            result = await mcp.call_tool(name, args)
        except MCPUnavailable:
            raise
        except MCPError as e:
            result = f"ошибка инструмента: {e}"
        if len(result) > _PREFETCH_RESULT_CAP:
            result = result[:_PREFETCH_RESULT_CAP] + "\n…[обрезано рантаймом]"
        out.append((name, args, result))
    return out


async def _parse_attachment_if_needed(item) -> None:
    """Распознать вложение элемента (документ/фото) и сохранить текст.

    Парсинг идёт в ВОРКЕРЕ, не в хэндлере Telegram: длинные документы не
    должны stall-ить приём сообщений. REPARSING после рестарта исключён
    флагом parsed в attachment.
    """
    raw = item["attachment"]
    if not raw:
        return
    meta = json.loads(raw)
    if meta.get("parsed"):
        return
    import documents

    try:
        data = _read_attachment(meta["path"])
        text, doc_meta = await documents.parse_document(
            data, meta.get("filename", ""), meta.get("mime", ""))
    except Exception as e:
        # Терминальная ошибка элемента: run_worker её отметит и уведомит.
        logger.exception("распознавание вложения упало: %s", e)
        raise

    if not documents.is_recognizable(text):
        text = "(распознавание не дало текста — возможно, фото без текста)"
    feed = documents.build_feed_text(meta["path"], {**meta, **doc_meta}, text)
    q.mark_parsed(item["id"], feed, doc_meta)


def _read_attachment(path: str) -> bytes:
    with open(path, "rb") as f:
        return f.read()


async def _process(bot, mcp: MCPClient, brain: Brain, item, is_resume: bool) -> None:
    item_key = item["idempotency_key"]

    if is_resume:
        messages = json.loads(item["messages"])
        pending = json.loads(item["pending_tool"])
        approved = item["confirm_decision"] == "yes"
        model = agent.decide_model(item["text"], bool(item["force_sonnet"]))
        outcome = await agent.resume_after_confirm(
            mcp, messages, pending, approved, model, item_key, "capture",
        )
    else:
        await _parse_attachment_if_needed(item)
        item = q.get_item(item["id"]) or item     # текст обновлён после парсинга
        model = agent.decide_model(item["text"], bool(item["force_sonnet"]))
        brain_text = await brain.get()           # может бросить MCPUnavailable
        tools = await mcp.list_tools()           # ← до любых записей: безопасно реквью
        history = q.recent_dialog(item["chat_id"])
        prefetch = await _prefetch_vault(mcp, item["text"])
        seed = await agent.build_seed(brain_text, _today(), tools, item["text"],
                                      history=history, prefetch=prefetch)
        outcome = await agent.run_loop(mcp, seed, model, item_key, "capture")

    await _handle_outcome(bot, item, outcome)


async def run_worker(bot, mcp: MCPClient, brain: Brain) -> None:
    """Бесконечный цикл обработки очереди."""
    recovered = q.recover_processing()
    if recovered:
        logger.info("crash-recovery: возобновлено %d зависших элементов", recovered)
    pruned = q.prune_done()
    if pruned:
        logger.info("очистка очереди: удалено %d завершённых элементов", pruned)

    while True:
        item = q.claim_resume()
        is_resume = item is not None
        if item is None:
            item = q.claim_next()
        if item is None:
            await asyncio.sleep(WORKER_POLL_SEC)
            continue

        try:
            await _process(bot, mcp, brain, item, is_resume)
        except LLMUnavailable as e:
            logger.warning("провайдер LLM недоступен: %s", e)
            await _handle_provider_failure(bot, item, str(e))
        except MCPUnavailable as e:
            attempts = q.requeue(item["id"], str(e))
            logger.warning("MCP недоступен (попытка %d): %s", attempts, e)
            if not item["offline_notified"]:
                await _send(
                    bot, item["chat_id"],
                    "Сохранил. Разложу, когда вернётся доступ к вольту "
                    "(Desktop сейчас недоступен).",
                )
                q.mark_offline_notified(item["id"])
            await asyncio.sleep(_backoff(attempts))
        except Exception as e:
            logger.exception("обработка элемента %s упала", item["id"])
            q.mark_error(item["id"], _safe_error(str(e)))
            await _send(bot, item["chat_id"], _user_error_message(str(e)))
