#!/usr/bin/env bash
# Сборка, сохранение/загрузка образа с диска и запуск через Docker Compose.
#
# Использование:
#   ./docker-commands.sh build
#   ./docker-commands.sh save
#   ./docker-commands.sh load
#   ./docker-commands.sh run
#   ./docker-commands.sh down
#
# Перед первым run (и при проблемах с правами) выполните ./init.sh — он
# подготовит host-каталог ./data для контейнерного пользователя 10001.
#
# Настройки (порт, ROOT_PATH, скорость /actual, имя образа и т.д.) берутся
# из .env (см. .env.example) или из переменных окружения:
#   PORT=9090 ./docker-commands.sh run
#   IMAGE=my-server:v1 ARCHIVE=my-server.tar ./docker-commands.sh save

set -euo pipefail

cd "$(dirname "$0")"

ARCHIVE="${ARCHIVE:-random-html-server.tar}"

usage() {
    cat <<EOF
Использование: $0 <команда>

Команды:
  build   Собрать образ через docker compose build
  save    Сохранить образ (имя берётся из compose.yaml) в файл $ARCHIVE
  load    Загрузить образ из файла $ARCHIVE
  run     Запустить сервис через docker compose up -d --no-build
  down    Остановить и удалить контейнеры через docker compose down

Параметры compose задаются в .env (см. .env.example) или переменными окружения.
Текущий файл архива: $ARCHIVE
EOF
}

case "${1:-}" in
    build)
        docker compose build
        ;;
    save)
        IMAGE_NAME="$(docker compose config --images | sed -n '1p')"
        if [ -z "$IMAGE_NAME" ]; then
            echo "Не удалось определить имя образа из compose.yaml" >&2
            exit 1
        fi
        docker save -o "$ARCHIVE" "$IMAGE_NAME"
        echo "Образ сохранён: $ARCHIVE ($IMAGE_NAME)"
        ;;
    load)
        docker load -i "$ARCHIVE"
        ;;
    run)
        # Prepare ./data so the container user (10001) can write SQLite logs.
        if [ -f ./init.sh ]; then
            bash ./init.sh
        fi
        docker compose up -d --no-build
        ;;
    down)
        docker compose down
        ;;
    *)
        usage
        exit 1
        ;;
esac
