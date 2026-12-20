# Подключение к существующим контейнерам PostgreSQL и Ollama

Для контейнеров на одном Docker-хосте с Linux amd64 и Compose v2. Если в старом проекте уже есть сервисы postgres и ollama, проще сохранить его и использовать [обычное обновление](epoz-upgrade.md) с compose.epoz-images.yml. Здесь описан запуск **отдельного** проекта rag-epoz из полного архива. Используйте один из вариантов.

## 1. Выберите контейнеры и тома

Распакуйте ZIP в новую папку epoz-odbc-update рядом с установкой. Выполняйте блоки PowerShell из каталога старой установки с .env и certs. При любой ошибке остановитесь. Не публикуйте .env и полный вывод compose config.

```powershell
$ErrorActionPreference = 'Stop'
function Invoke-Docker { & docker @args
    if ($LASTEXITCODE -ne 0) { throw 'Docker failed' }
}
$bundle = (Resolve-Path '../epoz-odbc-update').Path
foreach ($line in Get-Content "$bundle/SHA256SUMS") {
    $hash,$file = $line -split '\s+',2
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $bundle $file)).Hash -ne $hash) { throw $file }
}
Invoke-Docker load -i "$bundle/images.tar"
Invoke-Docker ps --format 'table {{.Names}}\t{{.Image}}'
Invoke-Docker volume ls
$pg = Read-Host 'Имя или ID PostgreSQL'
$ollama = Read-Host 'Имя или ID Ollama'
Invoke-Docker exec $ollama ollama list
Invoke-Docker inspect --format '{{json .NetworkSettings.Networks}}' $pg $ollama
```

Проверьте старые монтирования /data/documents и /models/reranker через docker inspect --format '{{json .Mounts}}' ИМЯ_СТАРОГО_APP. По умолчанию используются внешние тома rag_documents и rag_reranker_model. Для других имён задайте EPOZ_DOCUMENTS_VOLUME и EPOZ_RERANKER_VOLUME в .env. Для bind mounts адаптируйте обе привязки в рабочей копии YAML. Если тома не найдены, сначала проверьте расположение данных. Только для новой установки без прежних файлов можно создать пустые тома командами docker volume create rag_documents и docker volume create rag_reranker_model. При отсутствии модели реранкера задайте RERANKER=none.

Сохраните копию .env перед правками. Проверьте POSTGRES_USER, POSTGRES_DB и POSTGRES_PASSWORD для действующей БД. Для паролей со спецсимволами задайте в .env EPOZ_DATABASE_URL в формате postgresql+asyncpg://USER:PERCENT_ENCODED_PASSWORD@epoz-postgres:5432/DB. Сохраните авторизацию, ключи, настройки АРМ и отдельные подключения factory и ЕНС. Сверьте LLM_MODEL, EMBEDDING_MODEL и при необходимости EPOZ_CUSTOMER_LLM_MODEL с ollama list. Сохраните исходную модель эмбеддингов для существующего индекса.

## 2. Добавьте общую сеть один раз

Используйте свободное имя сети. Если уже подключили оба контейнера с указанными псевдонимами, пропустите этот блок. Прежние сети оставьте подключёнными. Публиковать порты БД и Ollama на хосте не нужно.

```powershell
Invoke-Docker network create rag-epoz-services
Invoke-Docker network connect --alias epoz-postgres rag-epoz-services $pg
Invoke-Docker network connect --alias epoz-ollama rag-epoz-services $ollama
```

PostgreSQL должен принимать подключения из этой сети на 5432 с проверкой пароля, Ollama должна слушать сетевой интерфейс контейнера на 11434. При пересоздании внешних контейнеров восстановите подключение и псевдонимы. Для другого имени сети укажите его также в EPOZ_SERVICES_NETWORK в .env.

## 3. Проверьте доступ до остановки старой версии

```powershell
$next = @('--project-directory',(Get-Location).Path,'-p','rag-epoz','-f',"$bundle/compose.epoz-existing.yml")
Invoke-Docker compose @next config --services
Get-Content -Raw "$bundle/check-epoz-existing.py" | docker compose @next run --rm --no-deps --pull never -T migrate python -
if ($LASTEXITCODE -ne 0) { throw 'Preflight failed' }
```

Ожидаются app, worker и proxy. Скрипт проверяет схему 0014 или 0015, pgvector и список моделей через /api/tags. Он ничего не скачивает. Убедитесь, что выбрана именно рабочая база. При ошибке проверьте сеть, права, теги моделей и тома.

## 4. Сохраните данные и обновите схему

Закройте доступ на время работ, дождитесь завершения заданий и остановите только старые proxy, app и worker командой docker stop с их фактическими именами. Не допускайте одновременной работы двух версий. Сохраните снимок документов, конфигурацию и сертификаты в защищённом месте. В примере POSTGRES_USER и POSTGRES_DB внутри контейнера PostgreSQL должны соответствовать выбранной базе и роли с правами резервного копирования. Если они отличаются, укажите фактические значения в командах pg_dump.

```powershell
$dump = 'before-epoz-' + (Get-Date -Format yyyyMMdd-HHmmss) + '.dump'
Invoke-Docker exec $pg sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f "$1"' backup "/tmp/$dump"
Invoke-Docker exec $pg pg_restore -l "/tmp/$dump"
Invoke-Docker cp "${pg}:/tmp/$dump" "./$dump"
Get-FileHash "./$dump"
```

После проверки копии примените миграцию. Она разрешает состояние preparing в check_runs. Существующие проверки сохраняются.

```powershell
Invoke-Docker compose @next run --rm --no-deps --pull never migrate
Invoke-Docker compose @next run --rm --no-deps --pull never migrate alembic current
```

Убедитесь, что получена 0015. Затем запустите три сервиса.

```powershell
Invoke-Docker compose @next up -d --no-deps --no-build --pull never app worker proxy
Invoke-Docker compose @next ps
Invoke-Docker compose @next logs --tail=50 app worker proxy
```

Проверьте /api/health/ready, вход, старые документы, поиск и подготовку закупки. Сохраните путь к архиву и параметры $next для обслуживания. Не запускайте общий up старого проекта. Старые наложения epoz-test-update в этом варианте не используются.

## 5. Откат до допуска пользователей

Если исходная схема была 0014 и миграция завершилась, при отсутствии черновиков preparing выполните следующие команды.

```powershell
Invoke-Docker compose @next stop proxy app worker
Invoke-Docker compose @next run --rm --no-deps --pull never migrate alembic downgrade 0014
Invoke-Docker compose @next run --rm --no-deps --pull never migrate alembic current
```

После подтверждения 0014 запустите прежние контейнеры командой docker start с их именами. Если миграция ещё не применялась, пропустите downgrade. При наличии черновиков или необходимости восстановления из копии следуйте разделу 5 [инструкции по откату](epoz-upgrade.md). Не удаляйте БД, сети и тома.
