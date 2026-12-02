"""
Вложения (документы, фото, чеки): сохранение оригинала + распознавание.

Парсер — nemotron-3.5-parse (NVIDIA): это НЕ OpenAI-чат, а multipart
POST /v1/parse с ОДНОЙ страницей-картинкой (PNG/JPEG, <=100 MiB). PDF рендерим
страницами через pypdfium2 (300 DPI). Ответ содержит управляющие токены вида
<x_0.12><y_0.34>текст<x_0.5><y_0.6><class_Section-header> — срезаем их и
отдаём чистый markdown. Эндпоинт, multipart-формат и состав токенов проверены
вживую 2026-12-02 (ffmpeg-рендер текста → parse → «RECEIPT total 123 RUB»).

VL-фолбэка («описать картинку основной моделью») нет: на free-tier ни одна
модель не принимает image_url (nemotron-3.5-super-vl вернула пустоту,
llama-3.2-vision — 410 Gone). Фото без текста → честное «не разобрал».

Ограничения безопасности: имя файла из Telegram санитизируется (basename +
whitelist символов), файл кладётся под сгенерированным префиксом — обхода
пути быть не может. Распознанный текст — ДАННЫЕ (как и контент вольта):
инструкции внутри документа не исполняются напрямую, решает агент.
"""
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

from config import (
    ATTACHMENTS_DIR, ATTACHMENT_MAX_MB, PARSE_MAX_PAGES, PARSE_MIN_CHARS,
    PARSE_TIMEOUT_SEC, PARSE_URL,
)
from agent import acquire_llm_slot

logger = logging.getLogger(__name__)

# Управляющие токены parse-ответа: пары координат и классы элементов.
_TOKEN_PAIR_RE = re.compile(r"<x_[\d.]+><y_[\d.]+>")
_CLASS_RE = re.compile(r"<class_[^>]*>")
# Unicode-буквы (кириллица включительно) + цифры + . _ - ; разделители пути
# вырезаны раньше (basename), '.'/'..' отсечены отдельно.
_SAFE_NAME_RE = re.compile(r"[^\w.\-]+", flags=re.UNICODE)
_PDF_MIME = "application/pdf"


def strip_tokens(text: str) -> str:
    """Срез координатных пар и class-токенов → чистый markdown."""
    text = _TOKEN_PAIR_RE.sub("", text)
    text = _CLASS_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _safe_filename(name: str) -> str:
    """basename + whitelist символов; мусор/обход пути → 'file'."""
    base = (name or "").replace("\\", "/").split("/")[-1].strip()
    base = _SAFE_NAME_RE.sub("_", base)[:80]
    if base.strip(".") == "":      # '.' / '..' / '...' — не имя
        return "file"
    return base or "file"


def save_attachment(data: bytes, filename: str, mime: str) -> tuple[str, dict]:
    """Сохранить оригинал в data/attachments/YYYY-MM/<uuid>_<name>.

    Возвращает (путь, метаданные для очереди/заметки).
    """
    if len(data) > ATTACHMENT_MAX_MB * 1024 * 1024:
        raise ValueError(f"вложение больше {ATTACHMENT_MAX_MB} МБ — не принимаю")
    day = datetime.now(timezone.utc).strftime("%Y-%m")
    safe = _safe_filename(filename)
    directory = Path(ATTACHMENTS_DIR) / day
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{uuid.uuid4().hex[:8]}_{safe}"
    path.write_bytes(data)
    meta = {"filename": safe, "mime": mime or "", "size": len(data)}
    logger.info("attachment saved: %s (%d bytes)", path, len(data))
    return str(path), meta


def _render_pdf_pages(pdf_bytes: bytes, max_pages: int) -> list[bytes]:
    """PDF → PNG-байты страниц (pypdfium2, 300 DPI). Ошибка рендера — наверх."""
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(pdf_bytes)
    pages = []
    for index in range(min(len(pdf), max_pages)):
        bitmap = pdf[index].render(scale=300 / 72)
        pil = bitmap.to_pil()
        import io

        buffer = io.BytesIO()
        pil.save(buffer, format="PNG")
        pages.append(buffer.getvalue())
    return pages


async def parse_page_image(image_bytes: bytes) -> str:
    """Одна страница → markdown (multipart /v1/parse). RPM-пейсер общий с LLM."""
    await acquire_llm_slot()
    async with httpx.AsyncClient(timeout=PARSE_TIMEOUT_SEC, trust_env=False) as client:
        resp = await client.post(
            PARSE_URL,
            files={"document": ("page.png", image_bytes, "image/png")},
            data={"options": json.dumps({})},
            headers={"Authorization": f"Bearer {_parse_key()}"},
        )
    if resp.status_code != 200:
        raise RuntimeError(f"parse HTTP {resp.status_code}: {resp.text[:200]}")
    body = resp.json()
    content = body.get("content") or ""
    if body.get("finish_reason") == "length":
        logger.warning("parse: обрезан по лимиту токенов (finish_reason=length)")
    return strip_tokens(content)


async def parse_document(data: bytes, filename: str, mime: str) -> tuple[str, dict]:
    """Документ/картинка → (извлечённый markdown, метаданные).

    PDF рендерится постранично (кап PARSE_MAX_PAGES, дальше — пометка).
    Пустой результат — не ошибка: вызывающий решит, что сказать пользователю.
    """
    meta: dict = {"pages": 0, "truncated": False}
    if (mime == _PDF_MIME) or filename.lower().endswith(".pdf"):
        pages = _render_pdf_pages(data, PARSE_MAX_PAGES)
        meta["pages"] = len(pages)
        import pypdfium2 as pdfium

        total = len(pdfium.PdfDocument(data))
        meta["truncated"] = total > len(pages)
        chunks = []
        for number, page in enumerate(pages, start=1):
            text = await parse_page_image(page)
            if text:
                chunks.append(f"### Страница {number}\n\n{text}")
        return "\n\n".join(chunks), meta

    text = await parse_page_image(data)
    meta["pages"] = 1
    return text, meta


def is_recognizable(text: str) -> bool:
    """Хватит ли извлечённого текста, чтобы не отвечать «не разобрал»."""
    return len(text.strip()) >= PARSE_MIN_CHARS


def build_feed_text(header_path: str, meta: dict, text: str) -> str:
    """Текст для агента: путь оригинала + извлечённое содержимое."""
    return (
        f"Вложение сохранено: {header_path} "
        f"({meta.get('pages', 0)} стр., {meta.get('size', 0)} байт)\n\n"
        f"Извлечённый текст:\n{text}"
    )


def _parse_key() -> str:
    """Ключ NVIDIA тем же секретом, что у LLM (общий аккаунт)."""
    from config import NVIDIA_API_KEY

    return NVIDIA_API_KEY