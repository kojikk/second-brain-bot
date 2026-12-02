"""Прямой клиент Bot API для возможностей, которых нет в PTB 21.6.

PTB 21.6 знает Bot API лишь частично: rich messages (10.1), виджеты (10.4),
ответы на widget_query — шлём сами через httpx. Тот же токен, тот же egress
через singbox-прокси (trust_env по умолчанию). Любая ошибка — наверх: caller
фолбэктит на обычный send_message.
"""
import logging

import httpx

from config import TELEGRAM_BOT_TOKEN

logger = logging.getLogger(__name__)

_API = "https://api.telegram.org"


async def _call(method: str, payload: dict) -> dict:
    url = f"{_API}/bot{TELEGRAM_BOT_TOKEN}/{method}"
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(url, json=payload)
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"{method}: {data.get('description', resp.status_code)}")
    return data.get("result", {})


async def send_rich_message(chat_id: int, markdown: str,
                            reply_markup: dict | None = None) -> dict:
    """Сообщение с rich-разметкой (заголовки, списки, таблицы, цитаты).

    markdown — GFM-подобный диалект Telegram (см. /bots/api/rich-messages):
    он берёт наш обычный markdown без конвертации, внутри rich_message.
    reply_markup — dict InlineKeyboardMarkup (confirm-кнопки).
    """
    payload: dict = {"chat_id": chat_id, "rich_message": {"markdown": markdown}}
    if reply_markup:
        payload["reply_markup"] = reply_markup
    return await _call("sendRichMessage", payload)