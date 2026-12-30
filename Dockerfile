# 容器内运行，宿主机可为 Rocky Linux 8 或 9（Docker / Podman）。
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . ./
RUN sed -i 's/\r$//' /app/docker/entrypoint.sh \
    && useradd --create-home --uid 10001 appuser \
    && chmod +x /app/docker/entrypoint.sh \
    && mkdir -p /app/env /app/config /app/.cache /app/log /app/excel \
    && chown -R appuser:appuser /app

USER appuser
EXPOSE 8000
ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["sh", "-c", "exec gunicorn --bind 0.0.0.0:8000 --workers ${GUNICORN_WORKERS:-1} --threads ${GUNICORN_THREADS:-16} --timeout ${GUNICORN_TIMEOUT:-300} app:app"]
