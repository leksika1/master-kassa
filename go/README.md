# Мастер-Касса на Go

Go-бот использует ту же PostgreSQL-схему и конфигурацию, что и Python-версия. Команды Telegram, допработы, претензии и кабинет владельца работают через один диспетчер. Один фоновый цикл опрашивает платежи и возвраты, восстанавливает выдачу ссылок по допработам и прерванные расследования претензий, а также запускает сводку. Доставка Telegram обрабатывает очередь отдельно. Записи в ЮKassa выполняются через RulesGuard.

## Сборка и запуск

Примените миграции к целевой PostgreSQL через `python -m alembic upgrade head`. Боту нужна ревизия `20261206_telegram_updates`. Из корня worktree соберите и запустите бота.

```powershell
Set-Location go
. ./env.ps1
go mod download
go build -o bin/master-kassa.exe ./cmd/master-kassa
./bin/master-kassa.exe
```

`env.ps1` размещает кэш модулей и сборки в `go/.cache`. Бот читает переменные окружения и корневой `.env`. Из корня репозитория соберите контейнер командой `docker build -f go/Dockerfile -t master-kassa-go .`. Для распознавания в distroless-образе используйте `STT_MODE=api`.

| Переменные | Назначение |
| --- | --- |
| `DATABASE_URL` | DSN PostgreSQL, включая `postgresql+asyncpg://`. При пустом DSN используются `DATABASE_HOST` и `POSTGRES_PASSWORD`. |
| `BUSINESS_KEY`, `CODIFIER_PATH` | Ключ сервиса и путь к его YAML-кодификатору. По умолчанию `demo` и `codifiers/auto_service.yaml`. |
| `TELEGRAM_BOT_TOKEN`, `MASTER_TG_IDS`, `OWNER_TG_IDS` | Токен и списки Telegram ID через запятую. В реальном режиме требуется хотя бы один владелец. |
| `TELEGRAM_API_BASE`, `TELEGRAM_PROXY` | Адрес Telegram Bot API и явный прокси HTTP, HTTPS или SOCKS5. |
| `MCP_MODE`, `YOOKASSA_MCP_TOKEN`, `PRODUCTION` | `fake` включает демооплату. `real` требует токен MCP и настройки LLM. `PRODUCTION=true` требует реальный режим. |
| `MCP_URL`, `MCP_TOOLS_SCHEMA`, `PAYMENT_RETURN_URL` | Адрес MCP, снимок схемы аргументов и адрес возврата после оплаты. |
| `MCP_TIMEOUT_SECONDS`, `MCP_READ_ATTEMPTS` | Таймаут MCP и число попыток чтения. По умолчанию 12 секунд и 3 попытки. |
| `LLM_API_KEY`, `LLM_MODEL`, `LLM_BASE_URL`, `LLM_PROXY` | Настройки OpenAI-совместимых Chat Completions. Прокси используется для LLM и API STT. |
| `STT_MODE`, `STT_API_KEY`, `STT_BASE_URL`, `STT_MODEL` | `api` вызывает `audio/transcriptions` и требует ключ. Модель по умолчанию `whisper-1`. |
| `STT_DEVICE`, `STT_COMPUTE_TYPE`, `STT_CPU_THREADS`, `STT_TIMEOUT_SECONDS`, `STT_PYTHON` | В режиме `local` Go запускает `faster-whisper` в отдельном процессе для каждой записи. `STT_PYTHON` задаёт путь к Python с установленной моделью. По умолчанию используются `large-v3-turbo`, `int8` и таймаут 30 секунд на запуск процесса, загрузку модели и распознавание. |
| `POLL_SECONDS`, `REMINDER_HOURS` | Интервал сверки и задержка напоминания. По умолчанию 5 секунд и 24 часа. |
| `OWNER_DIGEST_ENABLED`, `OWNER_DIGEST_TIME` | Автоматическая сводка владельцу. Время московское, по умолчанию 09:00. |

## Проверки

```powershell
Set-Location go
. ./env.ps1
go build ./...
go vet ./...
go test -count=1 ./...
go run ./cmd/codifier-check ../codifiers/auto_service.yaml ../codifiers/appliance_repair.yaml
```

Для Go-тестов с PostgreSQL задайте `GO_TEST_DATABASE_URL` для тестовой базы, к которой применён `alembic upgrade head` из `fix-round3`. Тест офлайн-миграций создаёт отдельную базу в том же кластере. Для него и теста остановки локального STT можно указать `GO_TEST_PYTHON` с путём к интерпретатору из Python-окружения проекта.

Запустите black-box набор из Python-worktree `fix-round3`. Укажите собранный Go-бинарник в `E2E_BOT_CMD` и задайте новую пустую папку внутри Go-worktree для `TMP` и `TEMP`.

```powershell
$testTemp = Join-Path 'C:/Users/Lenovo/Desktop/master-kassa-wt/go-int/go/.cache' ('e2e-' + [guid]::NewGuid())
New-Item -ItemType Directory -Force $testTemp | Out-Null
$env:TMP = $testTemp
$env:TEMP = $testTemp
$env:PYTHONDONTWRITEBYTECODE = '1'
$env:PYTHONPATH = "$PWD/src"
$env:E2E_BOT_CMD = '["C:/Users/Lenovo/Desktop/master-kassa-wt/go-int/go/bin/master-kassa.exe"]'
python -m pytest -q -p no:cacheprovider tests/e2e
```

Тестовый процесс создаёт временные базы, применяет миграции `fix-round3` и поднимает имитации Telegram, OpenAI и ЮKassa. Для уже запущенного тестового кластера задайте `E2E_DATABASE_URL`. В наборе 46 сценариев. При `E2E_BOT_CMD` сценарий с подменой загрузчика Whisper внутри Python пропускается. Остановка Go при зависшем загрузчике проверяется в `TestLocalCancellationTerminatesBlockedWhisperLoader`.

## Покрытие сценариев

| Сценарий | Пакеты Go | Покрытие в `tests/e2e` |
| --- | --- | --- |
| Приёмка, QR, доступ мастера, смета из голоса или текста, ручная правка, границы количества | `bot`, `services`, `codifier`, `llm`, `stt` | `test_master.py`, общие сценарии `flows.py` |
| Диагностика, счёт, явное согласие на карту, чек и повтор оплаты | `services`, `rules`, `mcp`, `worker` | `test_client.py` |
| Лимит, согласие клиента, выполнение допработ, списание, отказ и закрытие заказа | `extrawork`, `services`, `rules`, `worker` | `test_extra_work.py` |
| Ответ на смету допработ при потерянном подтверждении доставки, с кнопкой и без неё | `bot`, `extrawork`, `services` | `test_extra_work.py` |
| Претензия, гарантия, выбор позиций и оплата возврата по подтверждению владельца | `claims`, `rules`, `services` | `test_claims.py` |
| Сверка внешнего возврата, проверка подменённого callback и ограничение инструментов претензии | `claims`, `rules`, `llm` | `test_claims.py`, `test_security.py` |
| Выручка, задолженность, причины возвратов, команды и ежедневная сводка владельца | `ownerqa`, `bot`, `worker` | `test_owner.py` |
| Календарные интервалы в запросе владельца после маскирования ПДн | `llm`, `ownerqa` | `test_owner.py` |
| Потерянный ответ ЮKassa, некорректная страница MCP, перезапуск и повтор после Telegram `retry_after` | `bot`, `mcp`, `rules`, `worker` | `test_resilience.py` |
| Восстановление расследования с одной карточкой на владельца | `claims`, `services`, `worker` | `test_resilience.py` |
| До восьми чатов, порядок внутри чата и подтверждение обработанной части очереди после перезапуска | `bot`, `db` | `test_resilience.py` и `TestPollingRunsAtMostEightChats` |
| Остановка при зависшем загрузчике Whisper | `stt` | `test_resilience.py` для Python, `TestLocalCancellationTerminatesBlockedWhisperLoader` для Go |
| Офлайн-миграции Alembic, сохранение состояния сводки при upgrade и downgrade | `db` | `test_migrations.py` |

Перед отправкой очередь перепроверяет роль получателя. Поля `delivery_uncertain_at` и `delivered_parts` фиксируют попытку и подтверждённые части сообщения. При неоднозначном исходе запись остаётся в журнале для сверки. Если в БД применена `20261206_access`, очередь сохраняет роли в `recipient_role`, а доставка сводки использует `business_participants` и `digest_deliveries`. Таблица `handled_telegram_updates` хранит обработанные обновления по ID бота и обновления. Запись удаляется после подтверждения соответствующего смещения Telegram.

Go использует PostgreSQL. Режим демо с SQLite доступен в Python. Покрытие Go измеряется средствами Go отдельно от `pytest-cov`. Для локального STT в Go требуется Python с `faster-whisper`. API STT проверяется black-box сценарием с голосовым сообщением.
