# Random HTML Server

HTTP-сервер на Python (только стандартная библиотека, без внешних зависимостей), который:

- отдаёт бесконечный генерируемый HTML по `/actual` с настраиваемой скоростью;
- по любому другому пути внутри `ROOT_PATH` отдаёт детерминированную случайную HTML-страницу размером от 10 КиБ до 1000 МБ, где URL — seed;
- логирует каждое TCP-соединение и каждый HTTP-запрос в SQLite: IP/порт клиента, заголовки, тело, время начала/конца, длительность и количество переданных байт;
- собирается и запускается в Docker.

## Быстрый старт

### Docker Compose

Перед первым запуском подготовьте host-каталог `./data` (он монтируется в контейнер как `/data` для SQLite):

```bash
./init.sh
```

Скрипт создаёт `./data`. Если запустить его от root/через `sudo`, каталог получает владельца `10001:10001` (пользователь контейнера). Без root `chown` недоступен, поэтому скрипт выставляет права `a+rwX` — контейнер всё равно сможет писать логи. `./docker-commands.sh run` вызывает `./init.sh` автоматически.

```bash
docker compose up --build -d
docker compose logs -f server
```

Проверка:

```bash
# Случайная страница: размер и содержимое детерминированы для этого URL
curl -I http://localhost:8080/hello/world
curl http://localhost:8080/hello/world -o /tmp/page.html

# Бесконечный поток (прервите Ctrl+C)
curl -N http://localhost:8080/actual
```

Логи лежат в SQLite в host-каталоге `./data` (внутри контейнера — `/data/logs.sqlite3`).

```bash
docker compose exec server python - <<'PY'
import sqlite3
con = sqlite3.connect("/data/logs.sqlite3")
con.row_factory = sqlite3.Row
for row in con.execute("""
    SELECT id, started_at, ended_at, method, target, client_ip,
           status_code, route, bytes_sent
    FROM request_logs ORDER BY id DESC LIMIT 5
"""):
    print(dict(row))
PY
```

Остановка: `docker compose down` (логи в `./data` сохраняются; удалить их можно вручную вместе с каталогом).

Готовый набор команд через Docker Compose (сборка, сохранение/загрузка образа с диска, запуск):

```bash
./docker-commands.sh build   # docker compose build
./docker-commands.sh save    # docker save образа из compose.yaml в random-html-server.tar
./docker-commands.sh load    # docker load -i random-html-server.tar
./docker-commands.sh run     # docker compose up -d --no-build
./docker-commands.sh down    # docker compose down
```

То же самое для Windows (PowerShell):

```powershell
.\docker-commands.ps1 build
.\docker-commands.ps1 save
.\docker-commands.ps1 load
.\docker-commands.ps1 run
.\docker-commands.ps1 down
```

Если PowerShell блокирует запуск локальных скриптов:

```powershell
powershell -ExecutionPolicy Bypass -File .\docker-commands.ps1 build
```

### Docker без Compose

```bash
./init.sh
docker build -t random-html-server .
docker run --rm -p 8080:8080 -v "$PWD/data:/data" random-html-server
```

### Локально

Нужен Python 3.10+ (в Docker используется `python:3.12-slim`).

```bash
python3 -m app
# или с параметрами:
python3 -m app --host 127.0.0.1 --port 8080 --root-path /app --actual-rate 0
```

CLI-флаг `--help` показывает все параметры. Значения по умолчанию берутся из переменных окружения, флаги командной строки их переопределяют.

## Маршруты

Все маршруты монтируются под `ROOT_PATH` (по умолчанию `/`).

| Запрос | Ответ |
|---|---|
| `GET {ROOT_PATH}/actual` | `200`, бесконечный `text/html; charset=utf-8` (chunked для HTTP/1.1) |
| `HEAD {ROOT_PATH}/actual` | `200`, только заголовки, соединение закрывается |
| `GET {ROOT_PATH}/<любой путь>` | `200`, случайный HTML, `Content-Length` от 10 240 до 1 000 000 000 байт |
| `HEAD {ROOT_PATH}/<любой путь>` | `200`, те же заголовки и `Content-Length`, без тела |
| `POST/PUT/...` | `405 Method Not Allowed`, тело запроса всё равно читается и логируется |
| путь вне `ROOT_PATH` | `404 Not Found`, случайный HTML не отдаётся |

`{ROOT_PATH}/actual/`, `{ROOT_PATH}/actual?x=1` и `{ROOT_PATH}` — это обычные случайные страницы; специальным является только точный путь `{ROOT_PATH}/actual` (query-строка не влияет на маршрутизацию).

### `ROOT_PATH`

`ROOT_PATH` — это URL-префикс, под которым смонтирован сервер (удобно для reverse proxy). Нормализация: `app/` → `/app`, `/app/` → `/app`, `/` или пусто → корень.

Пример для `ROOT_PATH=/app`:

| Путь | Что будет |
|---|---|
| `/app/actual` | бесконечный поток |
| `/app/foo?x=1` | случайная страница, seed = `/app/foo?x=1` |
| `/app` | случайная страница |
| `/actual` | `404` |
| `/application` | `404` |

### `/actual` — бесконечный HTML

- Ответ начинается с `<!DOCTYPE html>`, `<head>` и открытого `<main id="actual">`; затем в документ бесконечно добавляются фрагменты `<section class="live-update">...</section>` с временем и случайным текстом. Закрывающих `</main>`, `</body>`, `</html>` нет — документ никогда не заканчивается.
- Для HTTP/1.1 используется `Transfer-Encoding: chunked`, для HTTP/1.0 — поток без `Content-Length` до закрытия соединения.
- Скорость задаётся `ACTUAL_RATE_BYTES_PER_SEC` (байт/с). `0` — без ограничения. По умолчанию 10 240 байт/с. Размер chunk адаптируется: при низких скоростях около 4 записей в секунду, но не больше `ACTUAL_CHUNK_BYTES`.
- Chunk с номером `k` (с 1) отправляется не раньше момента `start + k * chunk_size / rate`, поэтому средняя скорость не превышает лимит (с точностью до одного chunk и планировщика ОС); заголовки ответа уходят сразу.
- Клиент завершает поток, закрывая соединение; сервер фиксирует это в логах (`completed=0`, `error='client_disconnected'`).

### `/{любой путь}` — случайный HTML

- **Seed** — полный request target (путь + query-строка), например `/foo/bar?x=1`. Хост в seed не входит. Одинаковый URL всегда даёт одинаковый размер и побайтно одинаковое содержимое; разные URL — разные страницы. Для проверки в ответе есть заголовок `X-Random-Seed-Sha256`.
- **Размер** выбирается детерминированно из диапазона `[RANDOM_MIN_BYTES, RANDOM_MAX_BYTES]`:
  - по умолчанию `10 240` байт (10 КиБ) … `1 000 000 000` байт (1000 МБ в десятичном смысле);
  - если нужно ровно 1000 МиБ, установите `RANDOM_MAX_BYTES=1048576000`;
  - распределение по умолчанию — логарифмически равномерное (`log`): страницы в 10 раз больше встречаются в 10 раз реже, поэтому обычные запросы не скачивают почти всегда сотни мегабайт. Для равномерного распределения установите `RANDOM_SIZE_DISTRIBUTION=uniform`.
- **Генерация потоковая**: в памяти держится только текущий chunk (по умолчанию 64 КиБ), поэтому страница на 1 ГБ не занимает гигабайт RAM. `Content-Length` известен сразу.
- HTML валиден: фиксированный `<!DOCTYPE html>`, `<head>` со стилями, `<header>`, `<main>` со случайными блоками `<section>/<article>/<aside>` (заголовки, абзацы, списки) и закрывающие `</main></body></html>`. Длина документа всегда точно равна `Content-Length`.
- `HEAD` возвращает `Content-Length` и не генерирует тело.

## Конфигурация

Переменные окружения (и соответствующие CLI-флаги):

| Переменная | По умолчанию | CLI | Описание |
|---|---:|---|---|
| `HOST` | `0.0.0.0` | `--host` | Адрес прослушивания |
| `PORT` | `8080` | `--port` | TCP-порт |
| `ROOT_PATH` | `/` | `--root-path` | URL-префикс монтирования |
| `DB_PATH` | `./data/logs.sqlite3` (в Docker `/data/logs.sqlite3`) | `--db` | Путь к SQLite |
| `ACTUAL_RATE_BYTES_PER_SEC` (алиас `ACTUAL_RATE`) | `10240` | `--actual-rate` | Скорость `/actual`, байт/с; `0` — без лимита |
| `ACTUAL_CHUNK_BYTES` | `1024` | `--actual-chunk-bytes` | Максимальный размер chunk для `/actual` |
| `RANDOM_MIN_BYTES` | `10240` | `--random-min-bytes` | Минимальный размер случайной страницы |
| `RANDOM_MAX_BYTES` | `1000000000` | `--random-max-bytes` | Максимальный размер случайной страницы |
| `RANDOM_SIZE_DISTRIBUTION` | `log` | `--random-size-distribution` | `log` или `uniform` |
| `RANDOM_CHUNK_BYTES` | `65536` | `--random-chunk-bytes` | Размер chunk при отдаче случайных страниц |
| `CONNECTION_TIMEOUT_SECONDS` | `30` | `--connection-timeout` | Таймаут чтения/записи сокета, с |
| `MAX_BODY_LOG_BYTES` | `1048576` | `--max-body-log-bytes` | Сколько байт тела запроса хранить в БД; `0` — без ограничения |
| `HTTP_BACKLOG` | `1024` | `--backlog` | TCP listen backlog |

Пример для Compose: скопируйте `.env.example` в `.env` и измените нужные значения.

## Логирование в SQLite

База работает в режиме WAL, `synchronous=NORMAL`; запись идёт через одно соединение под lock, каждая операция логирования — отдельный autocommit-запрос. Ошибка записи лога не роняет обработку запроса (пишется в stderr).

### Таблица `connections`

Одна строка на TCP-соединение (HTTP keep-alive: несколько запросов — одна строка).

| Поле | Смысл |
|---|---|
| `id` | UUID соединения |
| `client_ip`, `client_port` | Реальный адрес пира (`X-Forwarded-For` не подменяет его, но сохраняется в заголовках) |
| `server_ip`, `server_port` | Локальный адрес сокета |
| `started_at`, `started_at_ms` | Время начала соединения (UTC ISO-8601 с микросекундами и Unix ms) |
| `ended_at`, `ended_at_ms` | Время конца соединения (NULL, пока соединение активно) |
| `duration_ms` | Длительность соединения |
| `request_count` | Число обработанных запросов |
| `bytes_sent` | Сумма `bytes_sent` всех запросов соединения |
| `close_reason` | `client_eof`, `client_close`, `timeout`, `client_disconnected`, `bad_request`, `request_line_too_long` и т.п. |

### Таблица `requests`

Одна строка на HTTP-запрос. Строка создаётся сразу после разбора заголовков (поэтому активный запрос уже виден с `started_at`, но `ended_at IS NULL`), а обновляется по завершении.

| Поле | Смысл |
|---|---|
| `id`, `connection_id`, `request_index` | Идентификатор запроса, ссылка на соединение, номер запроса в соединении (с 1) |
| `started_at`, `started_at_ms`, `ended_at`, `ended_at_ms`, `duration_ms` | Время начала/конца и длительность запроса |
| `client_ip`, `client_port`, `server_ip`, `server_port` | Адреса (дублируются для удобных запросов) |
| `method`, `target`, `path`, `query_string`, `http_version`, `request_line` | Строка запроса и её разобранные части |
| `headers_json` | Все заголовки как JSON-объект; повторяющиеся заголовки склеены через `", "` |
| `headers_list_json` | Все заголовки как JSON-массив `[["Имя", "значение"], ...]` с сохранением порядка, регистра и дублей |
| `body_size` | Полный размер тела запроса в байтах |
| `body_captured_size`, `body_truncated` | Сколько байт сохранено и был ли обрезан захват (`MAX_BODY_LOG_BYTES`) |
| `body_encoding`, `body_data` | `utf-8` + текст или `base64` + base64 для бинарных данных |
| `body_sha256` | SHA-256 всего тела (даже если сохранена только часть) |
| `trailers_json` | Chunked trailers как JSON-массив пар |
| `status_code`, `response_content_type` | Код и `Content-Type` ответа |
| `route` | `actual`, `random`, `not_found` или `invalid_request` |
| `seed` | Seed для случайной страницы (request target) |
| `planned_body_bytes` | Ожидаемый размер тела ответа (`Content-Length` для random/ошибок; NULL для `/actual`) |
| `body_bytes_sent` | Фактически отправлено байт тела ответа (без заголовков и chunked-разметки) |
| `bytes_sent` | Фактически записано в сокет байт по этому запросу: статусная строка, заголовки, chunked-разметка, тело, включая промежуточный `100 Continue` |
| `completed` | `1`, если ответ полностью отправлен (для бесконечного `/actual` всегда `0`); для `HEAD` — `1` |
| `error` | `client_disconnected`, `timeout`, описание ошибки чтения тела/генерации и т.п. |

Представление `request_logs` объединяет `requests` и `connections` и добавляет поля `connection_started_at`, `connection_ended_at`, `connection_started_at_ms`, `connection_ended_at_ms`, `connection_duration_ms`, `connection_close_reason`.

### Примеры запросов

```sql
-- Последние запросы
SELECT id, started_at, ended_at, method, target, client_ip, status_code,
       route, bytes_sent, body_bytes_sent, error
FROM request_logs
ORDER BY id DESC
LIMIT 20;

-- Заголовки конкретного запроса
SELECT id, headers_json, headers_list_json
FROM requests
WHERE id = 1;

SELECT json_extract(headers_json, '$."User-Agent"') AS user_agent
FROM requests
ORDER BY id DESC
LIMIT 10;

-- Соединения: начало, конец, длительность, объём отдачи
SELECT id, client_ip, client_port, started_at, ended_at,
       duration_ms, request_count, bytes_sent, close_reason
FROM connections
ORDER BY started_at_ms DESC
LIMIT 20;

-- Тела запросов (текст)
SELECT id, method, path, body_size, body_data
FROM requests
WHERE body_encoding = 'utf-8';
```

### Что важно знать о логах

- **IP клиента** — это адрес TCP-пира. Если сервер стоит за reverse proxy, тут будет IP прокси; исходный адрес из `X-Forwarded-For`/`Forwarded` доступен в `headers_json`.
- **`bytes_sent`** — это байты, успешно записанные сервером в сокет. Для случайной страницы, скачанной целиком, `bytes_sent` равен полному размеру HTTP-ответа на проводе (заголовки + тело). Для `/actual` это всё, что успели отправить до разрыва. Для `HEAD` — только заголовки.
- **Тело запроса** сохраняется целиком до `MAX_BODY_LOG_BYTES` (по умолчанию 1 МиБ). Если тело больше, в БД попадает префикс, но `body_size` и `body_sha256` считаются по всему телу. `MAX_BODY_LOG_BYTES=0` снимает ограничение (осторожно с очень большими телами и размером БД).
- **SQLite и параллельность**: писатель один (lock), читатели могут открывать базу параллельно благодаря WAL. Файл БД растёт вместе с логами; для продакшена стоит настроить ротацию/архивацию или периодически чистить старые строки.
- **HTTP**: сервер не делает TLS и не поддерживает HTTP/2; для HTTPS ставьте его за reverse proxy (например, nginx/Caddy). `Transfer-Encoding` в запросах поддерживается только `chunked`; при конфликтующих `Content-Length` или неизвестном `Transfer-Encoding` возвращается `400`.
- **Завершение работы**: по `SIGTERM`/`SIGINT` сервер перестаёт принимать новые соединения, закрывает активные сокеты, чтобы обработчики успели записать `ended_at` и итоговые байты, и закрывает БД.

## Тесты

```bash
python3 -m unittest discover -s tests -v
```

Тесты поднимают настоящий сервер на локальном эфемерном порту и временной SQLite-базе и проверяют:

- детерминизм размера и содержимого случайных страниц, точное совпадение `Content-Length`, границы диапазона, `HEAD`;
- бесконечность `/actual`, скорость отдачи, chunked-режим, HTTP/1.0, `HEAD`;
- логирование заголовков (включая дубли), IP/порта клиента, тела (UTF-8, base64, chunked + trailers, `Expect: 100-continue`, обрезка), времени начала/конца запроса и соединения, `bytes_sent` (сверяется с реальными байтами на проводе);
- keep-alive и pipelining (несколько запросов в одном соединении);
- `ROOT_PATH` и 404 вне корня;
- некорректные запросы и ошибки разбора.

## Структура проекта

```text
app/
  __main__.py    # CLI, сигналы, запуск сервера
  config.py      # конфигурация из env/CLI и валидация
  generator.py   # генераторы случайного и бесконечного HTML
  logstore.py    # SQLite-схема и запись логов
  server.py      # HTTP-обработчик, маршрутизация, логирование, rate limit
tests/               # unittest-тесты
init.sh              # подготовка ./data (права для контейнера 10001:10001)
docker-commands.sh   # build/save/load/run/down через Docker Compose (bash)
docker-commands.ps1  # то же для PowerShell
Dockerfile
compose.yaml
.env.example
```
