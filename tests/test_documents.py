"""Вложения: срез токенов parse, санитизация имён, оркестрация PDF→страницы."""
import json

import pytest

import config
import documents
import queue_db as q


# Реальный формат выдачи nemotron-3.5-parse (проверено вживую 2026-12-02):
_PARSE_FIXTURE = (
    "<x_0.0><y_0.0>RECEIPT total 123 RUB<x_0.998><y_0.1766><class_Section-header>\n"
    "<x_0.1><y_0.3>Кофе 200<x_0.4><y_0.33><class_Text>\n"
    "<x_0.1><y_0.5>Итого 123<x_0.4><y_0.53><class_Text><class_Footer>"
)


def test_strip_tokens_clean_markdown():
    out = documents.strip_tokens(_PARSE_FIXTURE)
    assert "RECEIPT total 123 RUB" in out
    assert "Кофе 200" in out
    assert "<x_" not in out and "<class_" not in out
    assert out.count("\n") >= 2          # строки сохранены, не склеены


def test_strip_tokens_collapses_blank_runs():
    out = documents.strip_tokens("a\n\n\n\nb")
    assert out == "a\n\nb"


def test_safe_filename_blocks_traversal_and_mangles():
    assert documents._safe_filename("../../etc/passwd") == "passwd"
    assert documents._safe_filename("a/b/c.pdf") == "c.pdf"
    assert documents._safe_filename("") == "file"
    assert documents._safe_filename("..") == "file"
    assert documents._safe_filename("...") == "file"
    long_name = documents._safe_filename("я" * 200 + ".pdf")
    assert len(long_name) <= 80


def test_safe_filename_keeps_cyrillic():
    """Русские имена не превращаем в подчёркивания — буквы это \w (Unicode)."""
    assert documents._safe_filename("Чек_кофе.pdf") == "Чек_кофе.pdf"
    assert documents._safe_filename("фото 2026-12-01.jpg") == "фото_2026-12-01.jpg"


def test_save_attachment_writes_under_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ATTACHMENTS_DIR", str(tmp_path))
    monkeypatch.setattr(documents, "ATTACHMENTS_DIR", str(tmp_path))
    path, meta = documents.save_attachment(b"data", "../../evil.pdf", "application/pdf")
    assert path.startswith(str(tmp_path))
    assert open(path, "rb").read() == b"data"
    assert meta == {"filename": "evil.pdf", "mime": "application/pdf", "size": 4}


def test_save_attachment_rejects_oversize(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ATTACHMENTS_DIR", str(tmp_path))
    monkeypatch.setattr(documents, "ATTACHMENTS_DIR", str(tmp_path))
    monkeypatch.setattr(config, "ATTACHMENT_MAX_MB", 0)
    monkeypatch.setattr(documents, "ATTACHMENT_MAX_MB", 0)
    with pytest.raises(ValueError):
        documents.save_attachment(b"x", "a.pdf", "application/pdf")


class _FakeParse:
    def __init__(self, pages_text):
        self.pages_text = pages_text
        self.calls = 0

    async def __call__(self, image_bytes):
        self.calls += 1
        return self.pages_text[min(self.calls, len(self.pages_text)) - 1]


@pytest.mark.asyncio
async def test_parse_document_pdf_joins_pages_and_caps(monkeypatch):
    monkeypatch.setattr(documents, "PARSE_MAX_PAGES", 3)
    fake = _FakeParse(["ONE", "TWO", "THREE"])
    monkeypatch.setattr(documents, "parse_page_image", fake)

    import pypdfium2 as pdfium

    class _FakePdf:
        def __init__(self, data):
            self._pages = [b"p1", b"p2", b"p3", b"p4", b"p5"]

        def __len__(self):
            return len(self._pages)

        def __getitem__(self, index):
            class _Page:
                def render(self, scale):
                    class _Bitmap:
                        def to_pil(self):
                            class _Pil:
                                def save(self, buffer, format):
                                    buffer.write(b"x" * 10)
                            return _Pil()
                    return _Bitmap()
            return _Page()

    monkeypatch.setattr(pdfium, "PdfDocument", _FakePdf)
    monkeypatch.setattr(documents, "_render_pdf_pages",
                        lambda data, cap: list(_FakePdf(data)._pages)[:cap])

    text, meta = await documents.parse_document(b"%PDF-fake", "doc.pdf",
                                                "application/pdf")
    assert meta["pages"] == 3 and meta["truncated"] is True
    assert "ONE" in text and "TWO" in text and "THREE" in text
    assert "### Страница 1" in text              # маркеры страниц на месте
    assert fake.calls == 3                        # кап страниц соблюдён


@pytest.mark.asyncio
async def test_parse_document_image_single_call(monkeypatch):
    fake = _FakeParse(["PHOTO TEXT"])
    monkeypatch.setattr(documents, "parse_page_image", fake)
    text, meta = await documents.parse_document(b"imgbytes", "photo.jpg", "image/jpeg")
    assert text == "PHOTO TEXT"
    assert meta == {"pages": 1, "truncated": False}
    assert fake.calls == 1


def test_is_recognizable_threshold(monkeypatch):
    monkeypatch.setattr(config, "PARSE_MIN_CHARS", 10)
    monkeypatch.setattr(documents, "PARSE_MIN_CHARS", 10)
    assert documents.is_recognizable("x" * 11)
    assert not documents.is_recognizable("short")
    assert not documents.is_recognizable("   ")


def test_build_feed_text_contains_path_and_text():
    feed = documents.build_feed_text(
        "/app/data/attachments/2026-12/ab_file.pdf",
        {"pages": 2, "size": 4096}, "распознанный текст")
    assert "/app/data/attachments/2026-12/ab_file.pdf" in feed
    assert "распознанный текст" in feed
    assert "2 стр." in feed


# --- очередь: миграция attachment и mark_parsed ---

def test_queue_migration_adds_attachment_column(tmp_path):
    """Боевая БД без колонки attachment мигрируется на лету."""
    import sqlite3

    config.QUEUE_DB_PATH = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(config.QUEUE_DB_PATH)
    conn.execute(
        """CREATE TABLE queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            idempotency_key TEXT UNIQUE NOT NULL,
            chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
            text TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            force_sonnet INTEGER NOT NULL DEFAULT 0,
            messages TEXT, pending_tool TEXT, confirm_decision TEXT,
            attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
            offline_notified INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)""")
    conn.commit()
    conn.close()

    q.init_db()                                  # миграция
    item_id, created = q.enqueue("k1", 1, 1, "текст")
    assert created
    item = q.get_item(item_id)
    assert item["attachment"] is None
    q.mark_parsed(item_id, "извлечённый текст", {"pages": 2})
    item = q.get_item(item_id)
    assert item["text"] == "извлечённый текст"
    meta = json.loads(item["attachment"])
    assert meta["parsed"] is True and meta["pages"] == 2


def test_enqueue_with_attachment_roundtrip(tmp_path):
    config.QUEUE_DB_PATH = str(tmp_path / "q.db")
    q.init_db()
    att = {"path": "/tmp/x.pdf", "filename": "x.pdf", "parsed": False}
    item_id, _ = q.enqueue("k1", 1, 1, "(вложение x.pdf)", attachment=att)
    item = q.get_item(item_id)
    assert json.loads(item["attachment"])["path"] == "/tmp/x.pdf"