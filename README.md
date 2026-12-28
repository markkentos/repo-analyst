# RepoMind

Навигатор по открытым Python-проектам на GitHub. Выберите версию, задайте вопрос по-русски или по-английски и откройте нужные строки на том же коммите. Можно увидеть цепочку вызовов с условиями, найти зависимые модули и тесты, составить план изменения или сравнить две версии.

**[Открыть сохранённый разбор Flask](docs/demo/flask.html)**. Для работы без сервера скачайте HTML-файл и откройте его в браузере. Внутри есть ответ, семь фрагментов исходника, переходы между методами и пример вопроса, для которого потребовался код приложения. [Как повторить запись](docs/demo/README.md).

## Первый запуск

Нужны Docker с Compose v2 или новее в режиме Linux-контейнеров, Python 3.12 и доступ к GitHub. Из корня репозитория запустите

```sh
python deploy/start.py
```

Откройте **[http://localhost:8787](http://localhost:8787)**. Используйте имя `localhost` для защищённой гостевой cookie. Скрипт создаёт локальные пароли в `.data/compose/`, собирает интерфейс и сервер, применяет миграции и готовит по две версии [трёх примеров](repomind/examples.json). Первая загрузка требует времени и доступной квоты GitHub. Платные ключи не нужны. При повторном запуске можно пропустить сборку или загрузку примеров флагами `--skip-build` и `--skip-seed`.

1. Выберите Flask 3.1.2. Спросите «Как входящий HTTP-запрос доходит до обработчика маршрута во Flask? Всегда ли будет вызвана функция приложения?».
2. Откройте ссылку у условия вызова. Сверьте строки с [проверкой результата предварительной обработки](https://github.com/pallets/flask/blob/2c1b30d0503cfb064f1cb252e6614a06915a362a/src/flask/app.py#L913-L920).
3. Перейдите к диаграмме, выберите связь и откройте место вызова. Для сравнения выберите базовый снимок 3.1.1 на вкладке изменений.
4. Экспортируйте ответ в Markdown или JSON. Удалите диалог через историю.

По умолчанию работает **статический анализ** с локальным извлечением фактов по правилам и лёгким векторным поиском. Этот режим обозначен в интерфейсе. Динамические переходы требуют дополнительной проверки. Исполнение тестов отключено до подключения [отдельного исполнителя](docs/runner.md).

## Как устроен проект

[Архитектура и схемы процессов](docs/architecture.md) · [Нагрузочные испытания](docs/performance.md) · [Оценка ответов и поиска](evaluation/README.md)

| Часть | Назначение |
| --- | --- |
| [web](web/) | React, TypeScript, CodeMirror и интерактивный граф. В сборке nginx раздаёт клиент и передаёт поток событий |
| [api](repomind/api/) | FastAPI, [контракт HTTP и SSE](docs/openapi.json), гостевые сессии, история, отчёты и экспорт |
| [ingest](repomind/ingest/) и [analysis](repomind/analysis/) | Разрешение ссылки в SHA, безопасное чтение архива, фильтрация, изолированный AST-разбор и граф Python |
| [store](repomind/store/) | PostgreSQL с pgvector, метаданные, очередь с арендой, локальное или S3-хранилище исходников |
| [search](repomind/search/) и [agent](repomind/agent/) | Поиск, граф, изменения, инструменты чтения, генерация и проверка ссылок |
| [runner](repomind/runner/) | Ограниченный запуск утверждённого профиля по явной команде гостя |
| [ops](repomind/ops.py) | Агрегаты работы сервиса и уведомления о сбоях |

## Управление стендом

```sh
docker compose ps
docker compose exec -T worker python -m repomind.cli list
docker compose exec -T monitor python -m repomind.ops
docker compose logs --tail 50 monitor
docker compose down
```

Обычное выключение сохраняет тома. Для полного удаления базы и объектов **этого стенда** используйте `docker compose down --volumes`. Удаляйте каталог `.data/compose/` с локальными учётными данными только после удаления томов. Для изменения конфигурации Compose редактируйте `.data/compose/app.env`, сохраняя сгенерированную строку подключения, и пересоздайте затронутые контейнеры. Пример переменных для запуска из исходников — [в .env.example](.env.example).

Гостевая сессия действует 24 часа. По умолчанию доступны 3 импорта, 20 вопросов и 3 утверждённых запуска тестов при наличии исполнителя. Статус открытости проверяется у GitHub при выдаче ранее собранного проекта новому гостю. При недоступности GitHub выдача может быть приостановлена. Используйте только публичные материалы без секретов. Автофильтр может пропустить чувствительные данные.

## Разработка из исходников

Поддерживается Python 3.12–3.13, Node.js от 22.18, npm и uv. Для локальной отладки можно использовать SQLite. Начальные настройки читаются из `.env` в корне. Следующие команды готовят окружение

```sh
uv sync --locked --extra encoder --extra s3
uv run python -m repomind.cli seed --with-base
npm --prefix web ci
```

Запустите три процесса из корня в разных терминалах и откройте [http://localhost:5173](http://localhost:5173).

```sh
uv run python -m uvicorn repomind.api.app:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log
uv run python -m repomind.worker
npm --prefix web run dev
```

### Локальные модели

[Манифест моделей](repomind/models.json) фиксирует ревизии и контрольные суммы. Для локальной генерации Qwen3 на CPU в уже собранном Compose-стенде выполните

```sh
python -m repomind.models generator
docker compose -f compose.yaml -f compose.model.yaml up -d --wait
```

Веса загружаются отдельно. На медленном CPU запрос может превысить лимит в 60 секунд. Для локальных эмбеддингов скачайте `python -m repomind.models encoder` и добавьте `-f compose.encoder.yaml` к команде Compose. При смене энкодера заново подготовьте снимки той же командой Compose с `exec -T worker python -m repomind.cli seed --with-base` вместо `up -d --wait`. Другие версии индекса сохраняются отдельно. Для остановки передайте тот же набор файлов и `down`.

### Проверки

[Матрица приёмки](docs/acceptance/matrix.md) связывает 30 сценариев с результатами и тестами конкретного коммита. Доступны [повторный запуск](evaluation/acceptance/README.md), [оценка качества ответов](evaluation/README.md) и [замеры нагрузки](docs/performance.md).

```sh
uv run ruff format --check repomind tests deploy evaluation
uv run ruff check repomind tests deploy evaluation
uv run mypy repomind deploy evaluation
uv run python -m pytest -W error
uv run python -m repomind.api.spec --check
npm --prefix web run typecheck
npm --prefix web run lint
npm --prefix web test
npm --prefix web run build
```

Для интеграционных проверок задайте `REPOMIND_TEST_DATABASE` со строкой подключения `postgresql+psycopg://…` к отдельной базе с суффиксом `_test` и правом создавать тестовые схемы. Для изменения контракта обновите его командами `uv run python -m repomind.api.spec` и `npm --prefix web run contracts`. Условия сравнения вариантов описаны в [протоколе оценки](docs/protocol.md).

Для браузерных сценариев используйте активное виртуальное окружение и команду `python -m tests.examples` из корня. В каталоге `web` выполните `npx playwright install chromium` и `npm run e2e`. Playwright сам запускает временный API и собранный клиент. На Linux для установки системных зависимостей браузера может потребоваться `npx playwright install --with-deps chromium`.

[Руководство оператора](docs/operations.md) описывает резервирование, отзыв снимков, откат, тарифы, лимиты, метрики и условия внешнего запуска.
