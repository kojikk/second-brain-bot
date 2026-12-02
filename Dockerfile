FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Системные зависимости: ffmpeg для конвертации OGG/Opus → WAV
# (голосовые Telegram приходят в OGG, LLM-модели шлём WAV).
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Python-зависимости отдельным слоем для кэша.
# cache-mount: скачанные wheels переживают неудачные сборки (прокси флейкает).
COPY requirements.txt .
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r requirements.txt

COPY . .

# Non-root: контейнер с сетевым доступом не должен бегать под root (H-4).
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app
USER appuser

CMD ["python", "-u", "telegram_bot.py"]
