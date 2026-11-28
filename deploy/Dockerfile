FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY migrations ./migrations
ENV DB_PATH=/data/marketplace.db PYTHONUNBUFFERED=1
# One worker: SQLite with WAL and an in-process limiter; plenty for this load.
CMD ["uvicorn", "app.gateway:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
