# Обновление проверки ЕПОЗ без интернета

Если PostgreSQL и Ollama работают отдельно от прежнего проекта Compose, используйте [инструкцию для существующих контейнеров](epoz-existing.md) из полного архива.

Инструкция для Docker Compose v2 на Linux amd64 или Docker Desktop с Linux-контейнерами. Команды PowerShell выполняются в каталоге **существующей** установки. Перед каждым следующим шагом проверяйте код завершения. При ошибке остановитесь и сохраните журнал локально. Не публикуйте вывод конфигурации с секретами.

## 1. Подготовка

Распакуйте один ZIP рядом с действующей установкой в новую папку. Полный вариант содержит два образа с тегом из VERSION. Облегчённый вариант содержит backend с миграциями и уже собранный frontend/dist. Файлы текущей установки, особенно старую папку epoz-test-update, оставьте на месте. Сверьте SHA-256 самого ZIP с digest артефакта GitHub до переноса на сервер.

```powershell
$bundle = (Resolve-Path '../epoz-odbc-update').Path
# Для облегчённого пакета вместо строки выше
# $bundle = (Resolve-Path '../epoz-test-update-new').Path
function Invoke-Docker { & docker @args
    if ($LASTEXITCODE -ne 0) { throw 'Docker failed' }
}
foreach ($line in Get-Content "$bundle/SHA256SUMS") {
    $hash,$file = $line -split '\s+',2
    if ((Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $bundle $file)).Hash -ne $hash) { throw $file }
}
Get-Content "$bundle/VERSION"
$base = @('-f','docker-compose.yml')
# Добавьте прежний CPU-файл и прочие локальные настройки, если они применялись
# $base += @('-f','docker-compose.cpu.yml')
$old = $base
# При действующем старом тестовом наложении добавьте его только к $old
# $old += @('-f','./epoz-test-update/compose.epoz-test.yml')
$priorDir = $env:EPOZ_TEST_UPDATE_DIR
Invoke-Docker compose @old ps
foreach ($s in 'app','worker','proxy') {
    $id = Invoke-Docker compose @old ps -q $s
    Invoke-Docker inspect --format '{{.Config.Image}} {{json .Mounts}}' $id
}
```

Сохраните прежнее имя проекта Compose, набор файлов и их порядок. Если команда ps не показывает действующую установку, исправьте параметры проекта. Проверьте прежние версии образов, привязки томов, доступность резервной копии и свободное место. Из $base исключите старые наложения на /srv/backend и /usr/share/nginx/html. Если они встроены в основной YAML, подготовьте рабочую копию YAML в том же каталоге без этих двух привязок и используйте её в $base. В $old оставьте исходный набор файлов. Убедитесь, что app и worker получают настройки из существующего .env, у worker нет токена запуска, а сервис migrate выполняет alembic upgrade head. Сохраните два независимых подключения EPOZ_MSSQL_CONNECTION_STRING и EPOZ_ENS_MSSQL_CONNECTION_STRING. Для АРМ нужны действующий публичный HTTPS-адрес, токен, EPOZ_INTEGRATION_ENABLED и EPOZ_INTEGRATION_ALLOW_QUOTES. Не заменяйте .env шаблоном.

## 2. Проверьте выбранный вариант до остановки

```powershell
if (Test-Path "$bundle/images.tar") {
    Invoke-Docker load -i "$bundle/images.tar"
    $next = $base + @('-f', "$bundle/compose.epoz-images.yml")
} else {
    $env:EPOZ_TEST_UPDATE_DIR = $bundle
    $next = $base + @('-f', "$bundle/compose.epoz-test.yml")
}
Invoke-Docker compose @next config --quiet
Invoke-Docker compose @next config --images
$probe = "import pyodbc,shutil; from app.main import app; from app.worker.main import HANDLERS; from epoz.checks import preparation; assert 'ODBC Driver 18 for SQL Server' in pyodbc.drivers() and 'check_run' in HANDLERS and shutil.which('tesseract')"
Invoke-Docker compose @next run --rm --no-deps --pull never --entrypoint python app -c $probe
Invoke-Docker compose @next run --rm --no-deps --pull never --entrypoint tesseract worker --list-langs
```

Требуются rus, eng, osd. Для облегчённого пакета нужны совместимые зависимости из requirements, ODBC 18, существующие образы под тегами $base, Compose с поддержкой !reset и права чтения каталогов для UID 10001 и nginx. Если проба неуспешна, используйте полный архив. Сохраните $next и путь к тестовым файлам для последующих команд обслуживания. Запуск без наложения может вернуть прежнюю версию.

## 3. Остановите запись и сделайте резервную копию

Дождитесь завершения активных проверок. Во время окна обслуживания исключите новые запуски из АРМ. Храните резервные копии в защищённом месте. Сделайте согласованный снимок тома документов средствами хранилища. Оставьте PostgreSQL и Ollama запущенными.

```powershell
$backup = Join-Path (Get-Location) ('backup-epoz-' + (Get-Date -Format yyyyMMdd-HHmmss))
New-Item -ItemType Directory $backup -ErrorAction Stop
Copy-Item .env,*compose*.yml,certs -Destination $backup -Recurse -ErrorAction Stop
Invoke-Docker compose @base stop proxy app worker
Invoke-Docker compose @base exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f /tmp/before-epoz.dump'
Invoke-Docker compose @base exec -T postgres pg_restore -l /tmp/before-epoz.dump
Invoke-Docker compose @base cp postgres:/tmp/before-epoz.dump "$backup/rag.dump"
Get-FileHash "$backup/rag.dump"
Invoke-Docker compose @next run --rm --no-deps --pull never migrate alembic current
```

Зафиксируйте прежнюю ревизию. Для исходной ветки ожидается 0014. Если установка старше, изучите промежуточные миграции и опробуйте обновление на копии. Миграция 0015 разрешает состояние preparing. Структурированная версия хранится в check_runs.params, исходный текст в DocumentFile, результаты в check_results. Старые проверки не требуют конвертации.

## 4. Примените миграции и замените три сервиса

```powershell
Invoke-Docker compose @next run --rm --no-deps --pull never migrate
Invoke-Docker compose @next run --rm --no-deps --pull never migrate alembic current
Invoke-Docker compose @next up -d --force-recreate --no-deps --no-build --pull never app worker proxy
Invoke-Docker compose @next ps
Invoke-Docker compose @next logs --tail=50 app worker proxy
```

Проверьте ревизию 0015, текущие теги и привязки через inspect, затем /api/health/ready по прежнему адресу. Проверьте вход, обычный поиск, ручную загрузку и запуск по тестовому ID из АРМ. До подтверждения должна открываться подготовка без результатов. Проверьте обновление страницы, выбор поставщика, сверку с ЕНС, 41 строку отчёта и Excel. Внешний клиент повторяет одну операцию с тем же Idempotency-Key и использует новый ключ для новой проверки. Одноразовые ссылки нельзя сохранять в журналах.

## 5. Откат

Остановите три обновлённых сервиса. Если проверка не прошла до допуска пользователей и прежняя ревизия была 0014, выполните команды ниже. При наличии черновиков preparing откат ограничения остановится. Дождитесь штатной очистки в новой версии, затем повторите. Не меняйте статус черновиков на queued. Если обновление схемы ещё не запускалось, пропустите downgrade.

```powershell
Invoke-Docker compose @next stop proxy app worker
Invoke-Docker compose @next run --rm --no-deps --pull never migrate alembic downgrade 0014
$env:EPOZ_TEST_UPDATE_DIR = $priorDir
Invoke-Docker compose @old up -d --force-recreate --no-deps --no-build --pull never app worker proxy
Invoke-Docker compose @old ps
```

Для аварийного восстановления загрузите дамп в **отдельную пустую БД** PostgreSQL 16 с pgvector через pg_restore --exit-on-error --no-owner. Сверьте ревизию, права доступа, документы и снимок файлов до переключения. Изменения после снимка требуют отдельного переноса. Сохраните рабочую БД и тома. Не запускайте down -v, prune, pull, сборку или общий up.
