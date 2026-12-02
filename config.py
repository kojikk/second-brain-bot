"""
Конфигурация и секреты второго-мозг-бота.

Источник правды — переменные окружения (.env вне репо / Docker secrets).
Секреты НИКОГДА не хардкодятся и не логируются. validate() — fail-closed
при старте: без обязательных значений процесс не поднимается.
"""
import os
from dotenv import load_dotenv

load_dotenv()


def _read_secret(value: str | None, file_env: str) -> str | None:
    """Предпочесть Docker-secret (файл), иначе env-литерал."""
    path = os.getenv(file_env)
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    return value


# ─── LLM (NVIDIA API, OpenAI-совместимый, free-tier) ──────────────────────────
# apinet.cloud удалён (декабрь 2026): минусовой баланс и dead-letter каждого
# сообщения. Роутер моделей — в agent.decide_model.
NVIDIA_API_KEY  = _read_secret(os.getenv("NVIDIA_API_KEY"), "NVIDIA_API_KEY_FILE")
NVIDIA_BASE_URL = os.getenv("NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1")
NVIDIA_MAIN_MODEL     = os.getenv("NVIDIA_MAIN_MODEL",
                                  "nvidia/nemotron-3.5-super-vl-120b-a12b")
NVIDIA_THINKING_MODEL = os.getenv("NVIDIA_THINKING_MODEL", "stepfun-ai/step-5-preview")
NVIDIA_FAST_MODEL     = os.getenv("NVIDIA_FAST_MODEL",
                                  "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning")
# Транскрипция голосовых: мультимодальная omni-модель тем же клиентом
# (проверено вживую 2026-12-02 — audio через input_audio).
TRANSCRIBE_MODEL = os.getenv("TRANSCRIBE_MODEL", NVIDIA_FAST_MODEL)

# Общий RPM-лимит: free-tier NVIDIA ~40 RPM на аккаунт (неофициально), поэтому
# один bucket на ВСЕ вызовы LLM (луп + транскрипция), а не на модель.
NVIDIA_RPM = float(os.getenv("NVIDIA_RPM", "35"))
# Таймауты: reasoning-модель (Step 5, 600B) отвечает ощутимо дольше основной.
LLM_TIMEOUT_SEC           = float(os.getenv("LLM_TIMEOUT_SEC", "120"))
LLM_TIMEOUT_THINKING_SEC  = float(os.getenv("LLM_TIMEOUT_THINKING_SEC", "300"))

# ─── Telegram ─────────────────────────────────────────────────────────────────
TELEGRAM_BOT_TOKEN       = _read_secret(os.getenv("TELEGRAM_BOT_TOKEN"), "TELEGRAM_BOT_TOKEN_FILE")
TELEGRAM_ALLOWED_USER_ID = int(os.getenv("TELEGRAM_ALLOWED_USER_ID", "0"))

# ─── Vault MCP (HTTP, Bearer) ─────────────────────────────────────────────────
MCP_URL    = os.getenv("MCP_URL", "http://192.168.1.50:8788/mcp")
MCP_TOKEN  = _read_secret(os.getenv("MCP_TOKEN"), "MCP_TOKEN_FILE")
MCP_TIMEOUT_SEC = float(os.getenv("MCP_TIMEOUT_SEC", "30"))

# Имя файла-«мозга» в вольте + TTL кэша.
AGENT_MD_PATH = os.getenv("AGENT_MD_PATH", "_system/agent.md")
AGENT_MD_TTL  = int(os.getenv("AGENT_MD_TTL", "900"))  # сек

# Структурные/удаляющие инструменты — двухфазные (dry-run → Telegram-confirm).
# edit_note сюда НЕ входит: правки контента обратимы через git-аудит вольта, а
# подтверждение в Telegram на каждый файл душило батчевые правки (/lint —
# «бесконечные dry-run'ы»). Двухшаговость edit_note (diff → confirm:true)
# остаётся на стороне MCP-сервера, без участия пользователя.
STRUCTURAL_TOOLS = {"move", "promote", "soft_delete"}

# ─── Rich messages и локальные тулы ───────────────────────────────────────────
# Ответы агента шлём rich-сообщениями (markdown как есть — Bot API 10.1);
# при любой ошибке — фолбэк на обычный HTML-путь (worker._send).
TG_RICH = os.getenv("TG_RICH", "1") not in ("0", "false", "no")

# ─── Веб-поиск: стек Tavily + Exa + Trafilatura ──────────────────────────────
# Tavily — ключевой поиск с готовым ответом; Exa — семантический поиск;
# Trafilatura — локальное чтение страниц (ключи не нужны).
TAVILY_API_KEY = _read_secret(os.getenv("TAVILY_API_KEY"), "TAVILY_API_KEY_FILE")
EXA_API_KEY = _read_secret(os.getenv("EXA_API_KEY"), "EXA_API_KEY_FILE")
SEARCH_MAX_RESULTS = int(os.getenv("SEARCH_MAX_RESULTS", "5"))
SEARCH_RPM = float(os.getenv("SEARCH_RPM", "10"))
READ_URL_MAX_CHARS = int(os.getenv("READ_URL_MAX_CHARS", "6000"))

# ─── Mini App «Граф» ──────────────────────────────────────────────────────────
# Встроенный HTTP-сервер отдаёт интерактивный граф вольта как Telegram Mini App.
# GRAPH_PUBLIC_URL — внешний HTTPS-адрес (Caddy на kojikk-server); если пуст,
# команда /graph честно скажет, что просмотрщик не настроен.
GRAPH_PORT       = int(os.getenv("GRAPH_PORT", "8090"))
GRAPH_PUBLIC_URL = os.getenv("GRAPH_PUBLIC_URL", "").rstrip("/")
GRAPH_DIR        = os.getenv("GRAPH_DIR", "/app/data/graph")
# Проект, чей код-граф (_system/graph/code/<project>.jsonl) показывает второй
# вид просмотрщика. Имя ограничено [a-z0-9-] (без обхода пути в read_file).
GRAPH_CODE_PROJECT = os.getenv("GRAPH_CODE_PROJECT", "second-brain-bot")
# Свежесть auth-подписи Mini App (initData) в секундах.
GRAPH_AUTH_MAX_AGE = int(os.getenv("GRAPH_AUTH_MAX_AGE", str(24 * 3600)))
# Точный origin LAN-интерфейса, например http://192.168.1.9:8090.
# Пустое значение отключает LAN-вход.
GRAPH_LAN_ORIGIN = os.getenv("GRAPH_LAN_ORIGIN", "")
GRAPH_LAN_CODE_TTL = 300
GRAPH_LAN_SESSION_TTL = 12 * 3600

# ─── Надёжность / очередь ─────────────────────────────────────────────────────
QUEUE_DB_PATH      = os.getenv("QUEUE_DB_PATH", "/app/data/queue.db")
MAX_STEPS          = int(os.getenv("MAX_STEPS", "20"))
WORKER_POLL_SEC    = float(os.getenv("WORKER_POLL_SEC", "1.0"))
MCP_RETRY_BASE_SEC = float(os.getenv("MCP_RETRY_BASE_SEC", "5"))
MCP_RETRY_MAX_SEC  = float(os.getenv("MCP_RETRY_MAX_SEC", "300"))
# Сколько секунд «processing» считается зависшим (crash-recovery возобновляет).
STALE_PROCESSING_SEC = int(os.getenv("STALE_PROCESSING_SEC", "120"))
# Сколько символов результата одного тула попадает в промпт (иначе read_file/search
# раздувают контекст и шаг стоит квадратично дороже).
TOOL_RESULT_MAX_CHARS = int(os.getenv("TOOL_RESULT_MAX_CHARS", "6000"))
# Таймаут одного запроса к LLM (SDK-дефолт молча висит минуту на каждый шаг).
LLM_TIMEOUT_SEC = float(os.getenv("LLM_TIMEOUT_SEC", "120"))
# Сколько раз ретраить элемент при недоступности ПРОВАЙДЕРА LLM (сеть/429/5xx/квота),
# прежде чем оформить его как ошибку. MCPUnavailable ретраится бессрочно (Desktop спит).
MAX_PROVIDER_ATTEMPTS = int(os.getenv("MAX_PROVIDER_ATTEMPTS", "8"))
# Хранить завершённые элементы очереди столько дней (чистка queue.db).
DONE_KEEP_DAYS = int(os.getenv("DONE_KEEP_DAYS", "30"))

TIMEZONE = os.getenv("TIMEZONE", "Europe/Moscow")

# ─── Вложения (документы, фото, чеки) ─────────────────────────────────────────
ATTACHMENTS_DIR   = os.getenv("ATTACHMENTS_DIR", "/app/data/attachments")
ATTACHMENT_MAX_MB = int(os.getenv("ATTACHMENT_MAX_MB", "20"))
# nemotron-3.5-parse — НЕ OpenAI-чат: multipart /v1/parse, одна страница-картинка.
PARSE_URL         = os.getenv(
    "PARSE_URL", "https://ai.api.nvidia.com/v1/retrieval/nvidia/nemotron-3.5-parse/parse")
PARSE_TIMEOUT_SEC = float(os.getenv("PARSE_TIMEOUT_SEC", "300"))
PARSE_MAX_PAGES   = int(os.getenv("PARSE_MAX_PAGES", "10"))
PARSE_MIN_CHARS   = int(os.getenv("PARSE_MIN_CHARS", "10"))

# ─── Учёт расхода токенов ─────────────────────────────────────────────────────
# NVIDIA free-tier денег не тратит: PRICING пустой → стоимость 0 (оставлен для
# провайдеров с оплатой). Учитываем токены и счётчик запросов против квоты.
PRICING: dict[str, dict[str, float]] = {}
USAGE_SOURCE = os.getenv("USAGE_SOURCE", "provider")
CHARS_PER_TOKEN = float(os.getenv("CHARS_PER_TOKEN", "3.5"))
# Суточная квота запросов free-tier NVIDIA (~10k на аккаунт, неофициально).
NVIDIA_DAILY_REQUEST_QUOTA = int(os.getenv("NVIDIA_DAILY_REQUEST_QUOTA", "10000"))
USAGE_DB_PATH = os.getenv("USAGE_DB_PATH", "/app/data/usage.db")


def validate() -> None:
    """Fail-closed: упасть на старте, если нет обязательной конфигурации."""
    missing = [
        name for name, val in (
            ("TELEGRAM_BOT_TOKEN", TELEGRAM_BOT_TOKEN),
            ("NVIDIA_API_KEY", NVIDIA_API_KEY),
            ("MCP_TOKEN", MCP_TOKEN),
            ("MCP_URL", MCP_URL),
        ) if not val
    ]
    if not TELEGRAM_ALLOWED_USER_ID:
        missing.append("TELEGRAM_ALLOWED_USER_ID")
    if MCP_TOKEN and len(MCP_TOKEN) < 32:
        raise SystemExit("FATAL config: MCP_TOKEN короче 32 символов (fail-closed).")
    if missing:
        raise SystemExit(
            "FATAL config: не заданы обязательные переменные: " + ", ".join(missing)
        )
