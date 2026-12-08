# Netflix Streaming ChatBI & MCP Analytics Platform
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONUTF8=1 \
    ALLOW_EXTERNAL_API=false \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Create a dedicated non-root user for secure container runtime
RUN useradd --create-home --shell /bin/bash appuser

COPY requirements.txt /tmp/requirements.txt
RUN grep -v -i '^pywin32==' /tmp/requirements.txt > /tmp/requirements-linux.txt \
    && pip install --upgrade pip \
    && pip install --no-cache-dir -r /tmp/requirements-linux.txt \
    && rm -f /tmp/requirements.txt /tmp/requirements-linux.txt

COPY --chown=appuser:appuser api ./api
COPY --chown=appuser:appuser app ./app
COPY --chown=appuser:appuser mcp_server ./mcp_server
COPY --chown=appuser:appuser src ./src
COPY --chown=appuser:appuser tools ./tools
COPY --chown=appuser:appuser data ./data
COPY --chown=appuser:appuser reports ./reports
COPY --chown=appuser:appuser docs ./docs

RUN mkdir -p /app/logs /app/data && chown -R appuser:appuser /app

USER appuser

# Deterministically bootstrap the 39-table 3NF SQLite warehouse (random_state = 42)
RUN python -m src.seed_warehouse

EXPOSE 8000 8501

CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
