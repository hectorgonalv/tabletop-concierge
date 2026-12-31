FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080 \
    PATH="/app/.venv/bin:${PATH}"

WORKDIR /app

RUN pip install --no-cache-dir uv

COPY pyproject.toml README.md ./
COPY tabletop_concierge ./tabletop_concierge
COPY data ./data

RUN uv sync --no-dev --extra gcp

RUN useradd --create-home --uid 10001 appuser && \
    mkdir -p /app/data/runtime && \
    chown -R appuser:appuser /app

USER appuser

EXPOSE 8080

CMD ["sh", "-c", "if [ -n \"$SESSION_DB_URL\" ]; then exec /app/.venv/bin/adk api_server --host 0.0.0.0 --port \"${PORT:-8080}\" --no-reload --session_service_uri \"$SESSION_DB_URL\" .; else exec /app/.venv/bin/adk api_server --host 0.0.0.0 --port \"${PORT:-8080}\" --no-reload .; fi"]
