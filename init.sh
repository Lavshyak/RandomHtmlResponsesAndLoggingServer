#!/usr/bin/env bash
# Подготовка host-каталога ./data для контейнера.
#
# Контейнер работает от UID:GID 10001:10001 (см. Dockerfile) и пишет логи в
# /data, куда монтируется ./data с хоста. Этот скрипт создаёт каталог и делает
# его доступным для записи контейнерному пользователю:
#   - от root (или с sudo): chown 10001:10001 + chmod;
#   - от обычного пользователя: chown недоступен, поэтому выдаются права на
#     запись для всех (a+rwX) — этого достаточно для bind mount.
#
# Использование:
#   ./init.sh
#   sudo ./init.sh          # аккуратные права 10001:10001
#   DATA_DIR=/srv/logs ./init.sh

set -euo pipefail

cd "$(dirname "$0")"

DATA_DIR="${DATA_DIR:-./data}"
APP_UID="${APP_UID:-10001}"
APP_GID="${APP_GID:-10001}"

mkdir -p "$DATA_DIR"

if chown -R "${APP_UID}:${APP_GID}" "$DATA_DIR" 2>/dev/null; then
    find "$DATA_DIR" -type d -exec chmod 0775 {} +
    find "$DATA_DIR" -type f -exec chmod 0664 {} +
    MODE="owner ${APP_UID}:${APP_GID}, dirs 0775, files 0664"
else
    echo "Внимание: не удалось выполнить chown ${APP_UID}:${APP_GID} (нужен root)." >&2
    echo "Выставляю права a+rwX; для аккуратных прав запустите: sudo ./init.sh" >&2
    chmod -R a+rwX "$DATA_DIR"
    MODE="a+rwX (рекомендуется запустить через sudo)"
fi

ABS_DIR="$(cd "$DATA_DIR" && pwd)"
echo "Каталог данных готов: $ABS_DIR"
echo "Права: $MODE"
ls -ld "$ABS_DIR"
