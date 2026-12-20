# syntax=docker/dockerfile:1
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    HOST=0.0.0.0 \
    PORT=8080 \
    ROOT_PATH=/ \
    DB_PATH=/data/logs.sqlite3

WORKDIR /app

RUN mkdir -p /data \
 && chown 10001:10001 /app /data

COPY --chown=10001:10001 app ./app

USER 10001:10001
VOLUME ["/data"]
EXPOSE 8080

CMD ["python", "-m", "app"]
