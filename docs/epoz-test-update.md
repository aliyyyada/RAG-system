# Тестовое обновление ЕПоЗ без интернета

Распакуйте ZIP в папку предыдущей установки RAG. После распаковки должны появиться
пути `epoz-test-update/backend` и `epoz-test-update/frontend/dist`. Если Windows создала
двойную папку `epoz-test-update`, команды ниже выберут внутреннюю. Выполняйте команды
из папки предыдущей установки, где лежат `.env` и `docker-compose.yml`.
Пакет использует её Docker-образы, настройки, сертификаты и тома.

## PowerShell

Проверьте, что предыдущая установка запущена и какие модели доступны.

```powershell
docker compose ps
docker compose exec -T ollama ollama list
```

Для проверки договора по разделу 19.2 нужен локальный тег `qwen3:4b`. Если тега нет,
для теста правил задайте `EPOZ_USE_LLM=false` в существующем `.env`. Для проверки п. 5.3
через модель задайте `EPOZ_USE_LLM=true` и `EPOZ_CUSTOMER_USE_LLM=true` при наличии
модели. Пункт 4.7 для ГОЗ использует `EPOZ_USE_LLM` и текст раздела 19.2 из загруженной
редакции ЕПоЗ.

Если предыдущая установка использует дополнительные файлы Compose, включите их
в `$base` в прежнем порядке. Пример для режима CPU приведён в комментарии.

```powershell
$base = @('-f', 'docker-compose.yml')
# $base += @('-f', 'docker-compose.cpu.yml')
$update = './epoz-test-update'
if (-not (Test-Path "$update/compose.epoz-test.yml")) { $update += '/epoz-test-update' }
if (-not (Test-Path "$update/frontend/dist/index.html") -or -not (Test-Path "$update/backend/app/main.py")) {
    throw 'The extracted EPOZ update is missing backend or frontend files.'
}
$env:EPOZ_TEST_UPDATE_DIR = $update
$test = $base + @('-f', "$update/compose.epoz-test.yml")

docker compose @test config --quiet
docker compose @test run --rm --no-deps --pull never --entrypoint python app -c "from app.main import app; from epoz.checks import runner"
```

Продолжайте после успешной проверки импорта. Если возник `ModuleNotFoundError`,
понадобится образ с зависимостями из соответствующей сборки.

Перед обновлением остановите приложения, которые могут записывать данные в базу,
и сделайте резервную копию. PostgreSQL и Ollama оставьте запущенными.

```powershell
docker compose @base stop proxy app worker
docker compose @base exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc -f /tmp/rag-before-epoz-test.dump'
docker compose @base cp postgres:/tmp/rag-before-epoz-test.dump .\rag-before-epoz-test.dump
```

После успешного копирования снимка проверьте миграции.

```powershell
docker compose @test run --rm --no-deps --pull never migrate
```

Если миграции завершились с кодом 0, запустите обновление.

```powershell
docker compose @test up -d --no-build --pull never --force-recreate --no-deps app worker proxy
docker compose @test ps -a
docker compose @test logs --tail=80 app worker proxy
```

Откройте прежний адрес приложения и вкладку «Проверка ЕПоЗ». Код сборки указан
в файле `COMMIT`. При последующих запусках используйте `docker compose @test`.

Для возврата к прежним контейнерам используйте исходный набор файлов Compose.
Если при обновлении применились новые миграции, сначала восстановите совместимую
копию базы. Команда `docker compose down -v` удаляет данные.
