FROM python:3.10-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PUBLISH_MODE=dry_run \
    PUBLISHER_DB_PATH=/app/data/publisher.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Run as an unprivileged user; the database lives in a volume it owns.
RUN useradd --create-home --uid 10001 publisher \
    && mkdir -p /app/data && chown -R publisher:publisher /app/data
USER publisher
VOLUME ["/app/data"]

EXPOSE 8080

# Dashboard only: generate + preview. It has no approve or publish endpoints.
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]
