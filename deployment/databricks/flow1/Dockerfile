# Pinned to bookworm: debian:trixie based images fail with "exec format error"
# on this Docker VM (same reason as deployment/cdc/sink/Dockerfile).
FROM python:3.12-slim-bookworm

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bronze_consumer.py inspect_delta.py verify_silver.py ./

CMD ["python", "-u", "bronze_consumer.py"]
