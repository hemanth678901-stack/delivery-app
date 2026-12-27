FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY backend ./backend
COPY frontend ./frontend
COPY main.py .

ENV EVAL_MODE=true \
    DISABLE_BACKGROUND_WORKER=false \
    WORKER_INTERVAL_SECONDS=30 \
    REMINDER_DELAY_MINUTES=240 \
    TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net \
    PORT=7860

EXPOSE 7860

CMD ["sh", "-c", "uvicorn backend.main:app --host 0.0.0.0 --port ${PORT:-7860}"]
