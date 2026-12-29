#!/bin/sh
set -eu

for dir in /app/env /app/config /app/log /app/excel /app/.cache; do
  if [ ! -d "$dir" ]; then
    mkdir -p "$dir"
  fi
  if [ ! -w "$dir" ]; then
    echo "ERROR: $dir 不可写（当前 UID=$(id -u)）。" >&2
    echo "Docker Compose 部署请在宿主机执行: mkdir -p env && sudo chown -R 10001:10001 env" >&2
    exit 1
  fi
done

if [ "${RUN_MIGRATIONS:-false}" = "true" ]; then
  echo "Applying database migrations..."
  alembic upgrade head
fi

exec "$@"
