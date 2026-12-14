FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

WORKDIR /app

# Create a non-root user for container security.
RUN adduser --disabled-password --gecos "" appuser

COPY pyproject.toml README.md ./
COPY support_triage_agent ./support_triage_agent
COPY scripts ./scripts

RUN pip install --no-cache-dir ".[gcp]" \
    && mkdir -p /app/data_local \
    && chown -R appuser:appuser /app

USER appuser

EXPOSE 8080

# Cloud Run expects the container to listen on $PORT on 0.0.0.0.
CMD ["sh", "-c", "adk api_server . --host 0.0.0.0 --port ${PORT:-8080}"]
