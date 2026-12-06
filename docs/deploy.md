# Развёртывание в Dokploy

## Первый запуск

Файл использует необязательный `env_file`. Установите на сервере Docker Compose 2.24 или новее.

1. В Dokploy добавьте сервис **Docker Compose**, выберите источник **Git**, репозиторий `git@github.com:leksika1/master-kassa.git`, ветку `main` и файл `compose.dokploy.yaml`. Для доступа к репозиторию добавьте публичную часть SSH-ключа Dokploy в GitHub → **Settings → Deploy keys** с правом чтения.
2. Включите создание `.env` из **Environment** и заполните переменные из таблицы. Задайте длинный случайный `POSTGRES_PASSWORD`. Для существующего тома меняйте его одновременно с паролем роли PostgreSQL. Оставьте PostgreSQL в сети Compose-проекта без опубликованного порта.
3. Включите **Auto Deploy**, оставьте **Watch Paths** пустым и скопируйте HTTPS-адрес webhook этого Compose-сервиса. Сохраните его как `DOKPLOY_WEBHOOK_BOT` в GitHub → **Settings → Environments → prod → Environment secrets**. Используйте адрес только в CI. GitHub Repository webhooks могли бы запускать выкладку до окончания проверок.

При пуше в `main` CI проверяет коммит, собирает образы и запускает smoke-проверки. Затем задания выкладки по одному обращаются к GitHub API с токеном на чтение. Непосредственно перед отправкой webhook задание сверяет актуальный SHA `refs/heads/main` с `GITHUB_SHA`. Если ветка уже сдвинулась, задание пишет уведомление и пропускает запрос. Новый коммит проходит свои проверки отдельно. В pull request выполняются тесты и smoke-проверки. [GitHub Actions](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency)

Проверка сокращает окно гонки. Если `main` сдвинется после сверки, но до чтения ветки в Dokploy, принятый запрос может развернуть новый коммит до завершения его CI. SHA в теле webhook служит для журнала. Dokploy собирает из ветки, выбранной в настройках сервиса. Сериализация распространяется на запросы CI, а HTTP `200` означает приём запроса. Результат сборки и выкладки проверяйте в **Deployments**.

В CI и Docker используются точные версии из `requirements.lock`, включая `pip` и сборочный `setuptools`. `requirements-dev.lock` дополняет его зависимостями тестов. При изменении `pyproject.toml` обновите прямые и транзитивные зависимости в этих файлах для Python 3.13. CI проверяет версии `pip-audit` по списку пакетов из собранного образа.

## Переменные окружения

| Переменная | Для чего нужна | Секрет |
| --- | --- | --- |
| `POSTGRES_PASSWORD` | Пароль Postgres, обязателен в Dokploy. | Да |
| `DATABASE_HOST` | Хост БД; Compose задаёт `postgres`, вручную не нужен. | Нет |
| `DATABASE_URL` | Полная строка подключения для внешней БД. Для встроенной БД оставьте пустой. | Да |
| `CODIFIER_PATH` | `codifiers/auto_service.yaml` (по умолчанию) или `codifiers/appliance_repair.yaml`. | Нет |
| `BUSINESS_KEY` | Стабильный уникальный ключ сервиса; задайте перед первым запуском. | Нет |
| `OWNER_TG_IDS` | Telegram ID владельцев через запятую. При `MCP_MODE=real` нужен хотя бы один владелец. | Нет |
| `MASTER_TG_IDS` | Telegram ID мастеров через запятую; обязателен хотя бы один. | Нет |
| `TELEGRAM_BOT_TOKEN` | Токен BotFather, обязателен для запуска. | Да |
| `TELEGRAM_PROXY` | Необязательный прокси только для Telegram, включая скачивание файлов. | Да |
| `LLM_PROXY` | Необязательный прокси для LLM и API STT. | Да |
| `MCP_MODE` | Обязателен. В Dokploy допустим только `real`. | Нет |
| `YOOKASSA_MCP_TOKEN` | Токен ЮKassa MCP, обязателен при `MCP_MODE=real`. | Да |
| `MCP_TIMEOUT_SECONDS` | Таймаут MCP в секундах; по умолчанию `12`. | Нет |
| `MCP_READ_ATTEMPTS` | Число попыток чтения MCP; по умолчанию `3`. | Нет |
| `MCP_TOOLS_SCHEMA` | Необязательный путь к контракту; `docs/mcp_write_contract.json` уже в образе. | Нет |
| `PAYMENT_RETURN_URL` | HTTPS-адрес возврата после оплаты; по умолчанию бот подставит ссылку на себя. | Нет |
| `LLM_BASE_URL` | Базовый OpenAI-совместимый URL, если используется другой провайдер. | Нет |
| `LLM_API_KEY` | Ключ LLM, обязателен в `real`. | Да |
| `LLM_MODEL` | Идентификатор модели, задаётся вместе с `LLM_API_KEY`. | Нет |
| `STT_MODE` | `local` по умолчанию в production, `api` для отдельного сервиса распознавания. | Нет |
| `STT_BASE_URL` | Базовый OpenAI-совместимый URL для API STT, если используется другой провайдер. | Нет |
| `STT_API_KEY` | Ключ распознавания, обязателен при `STT_MODE=api`. | Да |
| `STT_MODEL` | `large-v3-turbo` по умолчанию для `local`, `whisper-1` для `api`. | Нет |
| `STT_DEVICE` | `cpu` в production. Для отдельной GPU-среды доступны `cuda` и `auto`. | Нет |
| `STT_COMPUTE_TYPE` | `int8` по умолчанию. | Нет |
| `STT_CPU_THREADS` | Число потоков Whisper. По умолчанию берётся число доступных процессу логических ядер. | Нет |
| `STT_TIMEOUT_SECONDS` | Время ожидания локального распознавания. По умолчанию 30 секунд. | Нет |
| `POLL_SECONDS` | Интервал опроса статусов в секундах; по умолчанию `5`. | Нет |
| `REMINDER_HOURS` | Задержка напоминания в часах; по умолчанию `24`. | Нет |
| `OWNER_DIGEST_ENABLED` | Включение сводки владельцу; по умолчанию `false`. | Нет |
| `OWNER_DIGEST_TIME` | Время сводки по Москве, `ЧЧ:ММ`; по умолчанию `09:00`. | Нет |

Указывайте прокси с явным портом, без пути, параметров и фрагмента. Примеры: `https://proxy.example.invalid:443`, `socks5://USER:PASSWORD@proxy.example.invalid:1080`. Поддерживаются `http://`, `https://` и `socks5://`. Зарезервированные символы в логине и пароле кодируйте как `%HH` (например, `@` → `%40`). Пустое значение означает прямое подключение. ЮKassa MCP всегда подключается напрямую. Не публикуйте URL прокси, даже если он без пароля.

## Локальное распознавание речи

В production бот по умолчанию использует `faster-whisper` на CPU с `int8`. Образ устанавливает зависимости `stt-local` из `requirements.lock`, а процесс работает от UID/GID `10001`. Для внешнего распознавания укажите `STT_MODE=api` и `STT_API_KEY`.

При первом старте `large-v3-turbo` скачивает около 1,6 ГБ с Hugging Face. Том `whisper_models` сохраняет кэш `HF_HOME` между выкладками. После успешной загрузки можно включить `HF_HUB_OFFLINE=1`, чтобы запускать модель из кэша без сетевых проверок. Если серверу недоступен Hugging Face, можно заранее положить полный каталог модели CTranslate2 в том и указать путь к каталогу в `STT_MODEL`. Временные записи хранятся в `/tmp` на `tmpfs` и удаляются после обработки. [Файлы модели `large-v3-turbo`](https://huggingface.co/dropbox-dash/faster-whisper-large-v3-turbo/tree/main)

Пока модель загружается, бот обрабатывает текстовые сообщения. При сбое прогрева бот продолжает принимать текст. После исправления проблемы с загрузкой перезапустите контейнер, чтобы повторить прогрев. Для голосовых сообщений действуют лимиты 4 минуты и 19 МБ, скачивание ограничено 15 секундами. На процесс допускается одно локальное распознавание за раз. При занятости модели или таймауте бот предлагает отправить текст. В логах `stt_model_loaded` и `stt_transcription_seconds` видны длительности, а `stt_model_load_failed` показывает тип ошибки загрузки.

Для обычного VPS с 2–4 vCPU начните с `STT_MODEL=small`. Укажите `STT_CPU_THREADS` по выделенным vCPU, если контейнер видит больше ядер. `small` экономит процессор и память, но может чаще ошибаться в названиях деталей и на шумных записях. `medium` имеет смысл протестировать, если `small` ошибается на рабочих примерах и у сервера есть запас по времени и памяти. `large-v3-turbo` стоит оставлять, если она укладывается в целевое время на записях 10–30 секунд и даёт лучшую точность. Для смены модели обновите `STT_MODEL` в Dokploy и запустите выкладку.

Реальный тест помечен `slow` и запускается вручную. Для него подготовлен синтетический фрагмент на русском `tests/fixtures/stt_ru.wav` голосом `ru_RU-irina-medium` из Piper. [Карточка голоса](https://huggingface.co/rhasspy/piper-voices/blob/main/ru/ru_RU/irina/medium/MODEL_CARD)

После установки `.[dev,stt-local]` выполните в PowerShell из корня репозитория.

```powershell
$env:PYTHONPATH = "$PWD\src"
$env:RUN_REAL_STT = "1"
$env:STT_CPU_THREADS = "4"
python -m pytest -q -s -m slow -p no:cacheprovider
```

У `bot` и `migrations` корневая файловая система доступна для чтения. Временные голосовые файлы записываются в `/tmp` в памяти и удаляются после обработки.

## Один экземпляр бота

Используйте одну реплику. Бот удерживает сессионную advisory-блокировку на отдельном подключении к PostgreSQL на всё время работы. Второй экземпляр с той же БД завершится до запуска Telegram polling, сверки, уведомлений и сводки. Подключайтесь к PostgreSQL напрямую или через прокси в режиме сессионного пула. Один Telegram-токен должен обслуживаться одним развёртыванием с одной БД.

При перебое связи с Telegram сверка ЮKassa продолжает работать. При потере соединения, удерживавшего блокировку, приложение останавливается. Для штатной остановки используйте SIGTERM. Compose даёт боту до двух минут на завершение текущего обработчика и подтверждение обработанного обновления. Telegram сохраняет неподтверждённые обновления для повторной доставки. При аварийной остановке или сбое сети во время подтверждения уже обработанное обновление может прийти повторно.

## Проверка после выкладки

В Dokploy откройте **Deployments** и проверьте, что PostgreSQL перешёл в `healthy`, `migrations` завершился с кодом `0`, а `bot` работает. Сверьте SHA запуска CI с фактической ревизией по журналу клонирования или командой `git rev-parse HEAD` в checkout Dokploy. SHA в заголовке записи соответствует запросу CI. Просмотрите логи трёх сервисов и отправьте боту тестовую команду.

При неопределённом результате оплаты сначала сверьте операцию и её ID в кабинете ЮKassa. Владелец из `OWNER_TG_IDS` в личном чате с ботом запускает `/reconcile <номер операции> <ID в ЮKassa>` и проверяет статус в ответе. Команда сразу запускает сверку, поэтому проверяйте ID до отправки. Не инициируйте повторное списание вместо сверки.

## Повтор уведомления после потери ответа Telegram

В логе `notification_outcome_unknown` указан ID записи очереди. При завершении процесса во время отправки запись также остаётся с заполненным `delivery_uncertain_at`. Чтобы повторить попытку, остановите все экземпляры бота, проверьте запись и историю чата получателя. Если подтверждено отсутствие текущей части, сбросьте отметку попытки для проверенного ID в `psql`. Подставьте ID в переменную `notification_id`.

```sql
UPDATE notifications
SET delivery_uncertain_at = NULL, next_attempt_at = CURRENT_TIMESTAMP
WHERE id = :notification_id AND delivered_at IS NULL AND delivery_uncertain_at IS NOT NULL;
```

После запуска бот продолжит отправку с части после `delivered_parts`, то есть после уже подтверждённых Telegram частей.

## Резервное копирование

Рекомендуется сохранять копии PostgreSQL вне сервера Dokploy. Когда появится закрытый S3-бакет, добавьте **S3 Destination** и задачу типа **PostgreSQL** в разделе **Backups** сервиса Compose. Имя сервиса — `postgres`, имя БД и пользователя — `master_kassa`. Для начала можно использовать ежедневное расписание и хранить последние 30 копий. Запустите ручной бэкап из Dokploy, проверьте объект в бакете и выполните пробное восстановление. Для копирования всего тома есть **Volume Backups**. В этом случае согласуйте остановку PostgreSQL на время снимка и проверьте восстановление тома в отдельном окружении. [Копии БД](https://docs.dokploy.com/docs/core/databases/backups), [копии томов](https://docs.dokploy.com/docs/core/volume-backups).

Резервное копирование выполняется по расписанию Dokploy или вручную, независимо от CI. Без бакета сделайте архив командой `pg_dump` и перенесите его на отдельный диск или защищённый сервер. Перед несовместимой миграцией сначала остановите бота, чтобы сохранить последнее состояние записей.

### Ручная копия встроенной БД

На сервере Dokploy в Bash подставьте имя работающего Compose-проекта и абсолютный путь к его Compose-файлу.

```bash
set -euo pipefail
umask 077
compose_project='<имя проекта в Dokploy>'
compose_file='/absolute/path/to/compose.dokploy.yaml'
compose=(docker compose --env-file "$(dirname "$compose_file")/.env" -p "$compose_project" -f "$compose_file")
backup_dir="$HOME/master-kassa-backups"
install -d -m 700 "$backup_dir"
archive="$backup_dir/master-kassa-$(date -u +%Y%m%dT%H%M%SZ).dump"
temp_archive=$(mktemp "$backup_dir/.master-kassa.XXXXXXXX")
trap 'rm -f -- "$temp_archive"' EXIT
"${compose[@]}" exec -T postgres pg_dump -U master_kassa -d master_kassa \
  --format=custom --no-owner --no-acl > "$temp_archive"
"${compose[@]}" exec -T postgres pg_restore --list < "$temp_archive" > /dev/null
mv -- "$temp_archive" "$archive"
trap - EXIT
printf '%s\n' "$archive"
```

Если приложение использует внешнюю БД через `DATABASE_URL`, снимайте копию с неё подходящим клиентом `pg_dump` с доступом на чтение.

## Пробное восстановление

Скопируйте ручной архив или скачайте копию PostgreSQL из бакета в закрытый каталог. Для проверки восстановите архив в отдельный PostgreSQL 16 без доступа к рабочему боту. Команды ниже подходят для ручного `.dump` и сжатого дампа Dokploy `.sql.gz`.

```bash
set -euo pipefail
umask 077
archive=/secure/path/master-kassa.dump
export POSTGRES_PASSWORD
read -rsp 'Пароль временной БД: ' POSTGRES_PASSWORD
printf '\n'
docker run -d --rm --name master-kassa-restore --network none \
  -e POSTGRES_USER=master_kassa -e POSTGRES_DB=master_kassa -e POSTGRES_PASSWORD postgres:16
unset POSTGRES_PASSWORD
for attempt in {1..30}; do
  if docker exec master-kassa-restore pg_isready -q -h 127.0.0.1 -U master_kassa -d master_kassa; then break; fi
  sleep 1
done
docker exec master-kassa-restore pg_isready -h 127.0.0.1 -U master_kassa -d master_kassa
if [[ "$archive" == *.gz ]]; then
  gzip -t "$archive"
  read_dump() { gzip -dc -- "$archive"; }
else
  read_dump() { cat -- "$archive"; }
fi
read_dump | docker exec -i master-kassa-restore \
  pg_restore --exit-on-error --single-transaction --no-owner --no-acl \
  -U master_kassa -d master_kassa
docker exec -i master-kassa-restore psql -X -v ON_ERROR_STOP=1 -U master_kassa -d master_kassa <<'SQL'
SELECT version_num FROM alembic_version;
SELECT type, count(*) FROM approvals GROUP BY type ORDER BY type;
SELECT status, count(*) FROM payment_ops GROUP BY status ORDER BY status;
SELECT status, count(*) FROM refund_ops GROUP BY status ORDER BY status;
SQL
```

Сверьте ревизию с версией приложения на момент копии. Проверьте несколько известных согласий и незавершённых операций по ID, суммам, статусам и ID провайдера. По завершении проверки остановите временный контейнер командой `docker stop master-kassa-restore`.

Для восстановления рабочего сервиса остановите бота и приостановите выкладки. Если исходная БД доступна, сохраните отдельную свежую копию. Восстановите проверенный архив в пустую БД PostgreSQL 16 в новом томе, сохранив исходный том для разбора. Повторите сверку и подключите восстановленный том к сервису `postgres` с тем же пользователем и паролем, что в Dokploy. Перед запуском бота проверьте в кабинете ЮKassa платежи и возвраты, созданные после времени копии, и согласуйте сверку операций. Возобновите выкладки после проверки бота на восстановленной БД.

## Откат приложения

Приостановите CI-выкладки, проверьте очередь Dokploy и сделайте резервную копию. Найдите SHA последнего рабочего коммита в **Deployments** и проверьте совместимость кода с текущей схемой. Создайте временную ветку от этого SHA. Отключите **Auto Deploy**, укажите временную ветку в существующем сервисе и запустите **Deploy** вручную с прежним именем Compose-проекта и томом БД. После проверки исправления верните ветку `main` и включите **Auto Deploy**.

Миграции автоматически не откатываются. Downgrade `20261206_final_review` до `20261205_owner_qa` разрешён, когда в `payment_ops.candidate_provider_id` нет значений. При наличии таких ID PostgreSQL прервёт миграцию и сохранит данные. Сначала завершите сверку в совместимой версии приложения. Если откат схемы всё равно требуется, используйте проверенную копию и порядок восстановления выше.

## Архитектурные решения

- [ADR 0001. Локальный Whisper](decisions/0001-stt-local-whisper.md)
- [ADR 0002. Провайдер и модель LLM](decisions/0002-llm-provider-and-model.md)
- [ADR 0003. Выкладка через Dokploy](decisions/0003-deployment-dokploy.md)
- [ADR 0004. Параллельный порт на Go](decisions/0004-go-port-in-parallel.md)
