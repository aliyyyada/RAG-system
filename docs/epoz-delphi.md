# АРМ «Договор» → проверка ЕПОЗ

Кнопка «Проверить по ЕПОЗ» запускает один POST. Получив HTTP 202, откройте значение поля `url` целиком в системном браузере. Дальше браузер сам показывает этапы, документы и результаты. Ожидать получения файлов в АРМ не требуется.

## Контракт сервера АРМ

Используйте доверенный HTTPS-адрес предприятия. Замените домен примера. Серверный посредник должен аутентифицировать сотрудника, проверить его право видеть пакет и закрытые цитаты ЕПОЗ, а затем сам добавить постоянный токен. Установленный на рабочих местах EXE нельзя считать защищённым хранилищем. Не встраивайте токен в EXE, браузер, URL или журналы. Проверяйте сертификат и не пересылайте Authorization при перенаправлениях.

```http
POST /api/checks/integration/launch HTTP/1.1
Host: epoz.example.kz
Content-Type: application/json
Authorization: Bearer <секрет из хранилища сервера>
Idempotency-Key: 53d6c760-89d1-4cc7-8461-b3353142d0e7

{"package_id":71261}
```

Обязательно только целое `package_id` от 1 до 2147483647. Необязательные поля верхнего уровня — строка `external_user_id` (до 200 символов, для учёта), `procurement_type` (`sole_supplier` или `competitive`), строки `procurement_basis`, `winner_name` и положительный `winner` (внешний id документа КП). Передавайте только подтверждённые параметры. Имя пользователя не предоставляет прав.

```json
{"package_id":71261,"run_id":125,"status":"queued","url":"https://epoz.example.kz/epoz/integration/open#ticket=ONE_TIME_TICKET"}
```

Генерируйте новый случайный UUID на каждое намеренное нажатие. Сохраните тот же необязательный Idempotency-Key при сетевом повторе с тем же телом. Пока проверка хранится в ЕПОЗ, повтор вернёт её текущий статус и новую одноразовую ссылку. Без ключа каждый запрос независим. Не журналируйте ответ и не передавайте ссылку сервисам предпросмотра. Проверьте HTTPS и точный домен перед открытием. Сохраните часть после `#`, она не попадает в HTTP access log. Ссылка действует 120 секунд по умолчанию. После обмена обновление страницы работает в том же браузере до истечения сессии.

## Примеры для доверенного узла

В curl для одного нового запроса (повторяйте с сохранённым KEY). Не включайте трассировку.

```bash
KEY=$(uuidgen)
curl --fail-with-body --silent --show-error \
  -H "Authorization: Bearer $EPOZ_INTEGRATION_TOKEN" \
  -H "Idempotency-Key: $KEY" -H 'Content-Type: application/json' \
  --data '{"package_id":71261}' https://epoz.example.kz/api/checks/integration/launch
```

PowerShell на доверенном тестовом компьютере с временно предоставленным секретом.

```powershell
$base = 'https://epoz.example.kz'
$headers = @{ Authorization = "Bearer $env:EPOZ_INTEGRATION_TOKEN"
              'Idempotency-Key' = [guid]::NewGuid().ToString() }
$r = Invoke-RestMethod -Method Post -Uri "$base/api/checks/integration/launch" -Headers $headers -ContentType 'application/json' -Body '{"package_id":71261}' -MaximumRedirection 0
if ($r.url.StartsWith("$base/epoz/integration/open#ticket=")) { Start-Process $r.url }
```

Delphi 11+ для Windows, стандартные RTL и WinAPI. Пример для доверенного стенда. Для настольного клиента в промышленной среде вызывайте свой посредник с аутентификацией сотрудника. Перенесите добавление Bearer на сервер. HTTP-вызов выполняйте вне потока интерфейса.

```pascal
uses System.SysUtils, System.Classes, System.JSON, System.Net.HttpClient,
     Winapi.Windows, Winapi.ShellAPI;

procedure CheckPackage(Id: Integer; const Token, RequestId: string);
const Base = 'https://epoz.example.kz';
var C: THTTPClient; Body: TStringStream; R: IHTTPResponse;
    J: TJSONValue; Link: string;
begin
  C := THTTPClient.Create;
  try
    C.HandleRedirects := False;
    C.ConnectionTimeout := 10000;
    C.ResponseTimeout := 30000;
    C.CustomHeaders['Authorization'] := 'Bearer ' + Token;
    C.CustomHeaders['Idempotency-Key'] := RequestId;
    C.ContentType := 'application/json';
    Body := TStringStream.Create(Format('{"package_id":%d}', [Id]), TEncoding.UTF8);
    try
      R := C.Post(Base + '/api/checks/integration/launch', Body);
    finally
      Body.Free;
    end;
    if R.StatusCode <> 202 then
      raise Exception.CreateFmt('HTTP %d', [R.StatusCode]);
    J := TJSONObject.ParseJSONValue(R.ContentAsString(TEncoding.UTF8));
    try
      if not (J is TJSONObject) then raise Exception.Create('Invalid JSON');
      Link := J.GetValue<string>('url');
      if not Link.StartsWith(Base + '/epoz/integration/open#ticket=') then
        raise Exception.Create('Invalid URL');
      if ShellExecute(0, 'open', PChar(Link), nil, nil, SW_SHOWNORMAL) <= 32 then
        raise Exception.Create('Browser unavailable');
    finally
      J.Free;
    end;
  finally
    C.Free;
  end;
end;
```

## Ошибки и маршруты

Коды 401 означают неверный токен или погашенную/просроченную ссылку, 403 — функция, диагностика или цитаты запрещены, 404 — ресурс недоступен с этой сессией, 409 — нет редакции или конфликт ключа, 422 — ошибка параметров, 429 — повторить через минуту, 502 — ошибка диагностики SQL, 503 — неполная конфигурация. При 5xx и сетевых сбоях повторяйте запуск с прежним ключом. После 202 ошибки источника и обработки отображаются внутри проверки.

Все пути ниже относительно `/api/checks/integration`. Для сервера доступны POST `/launch` и, при отдельном разрешении, POST `/packages/71261/inspect`. Диагностика синхронно вызывает процедуру и возвращает только метаданные документов. Лимиты на установку за минуту — 60 серверных запросов, из них до 5 диагностических, 240 обменов и 120 неверных авторизаций.

Браузер отправляет POST `/exchange` с JSON `{"ticket":"…"}`. Получает `run_id` и Secure HttpOnly SameSite=Strict cookie с путём конкретной проверки. Все последующие пути относительно `/runs/{run_id}` требуют этой cookie.

| Метод и суффикс | Результат |
| --- | --- |
| GET без суффикса | Состояние, документы, критерии, доказательства и цитаты |
| GET /files/{file_id} | Оригинал |
| GET /files/{file_id}/text | Извлечённый текст |
| POST /files/{file_id}/page/{number} | PNG страницы PDF с 1, тело `{"quote":""}` |
| GET /report.xlsx | Отчёт Excel |
| POST /prepare | Изменение версии пакета или явный запуск (multipart/form-data) |

После documents_loading, documents_loaded, extracting и classifying сервер переходит в `status=preparing`. В этом состоянии задания проверки критериев нет. Обновление страницы обращается к GET с уже выданной cookie. Дозагрузка ставит в очередь разбор новых файлов. Только явный запуск переводит подготовленную версию через queued, running и processing в done с этапом completed. При сбое возвращается error с этапом failed. Прежние пакеты без признака workflow продолжают прежний цикл.

В форме /prepare поле change содержит JSON. Для ручной проверки суффикс тот же относительно /api/checks/{run_id}. Версию читайте из params.draft.version при каждом открытии. Фрагменты должны покрывать все файлы. Границы start отсчитываются в символах Unicode от начала неизменённого текста с маркерами страниц, первый фрагмент начинается с нуля. Внутри одного файла начало следующего фрагмента задаёт конец предыдущего.

```json
{"action":"save","version":1,"basis":"6.6.2(39)","selected":"1234567890","docs":[{"file":5,"start":0,"role":"note","inn":"1234567890","reviewed":false}],"links":{},"fixes":{},"sets":[]}
```

* save пересчитывает извлечённые сведения и матрицу. Поля суммы в change запрещены. Роли берите из params.draft.roles.
* upload принимает ещё одно поле upload с одним бинарным файлом. delete требует remove с идентификатором ручного файла. Сохраните изменения перед этими операциями.
* start использует схему save и требует подтверждения поставщика. Сервер самостоятельно вычисляет применимость по документам. Ошибка 422 содержит причину. При 409 перечитайте состояние и проверьте версию перед повтором.
* links связывает ID строки документа с ID базовой строки. sets задаёт явные группы идентификаторов для объединения либо разделения. fixes содержит разрешённые исправления OCR по ID строки и полю. Группы и исправления фиксируются в отчёте.

В launch предусмотрены необязательные supplier_inn и amount_hint (строки). Эти и прежние внешние подсказки не заменяют сведения из документов. Кнопка АРМ продолжает передавать только package_id. Источник factory доступен исключительно через существующую процедуру, ЕНС читается отдельным подключением.

Для существующей установки используйте epoz-upgrade.md из архива обновления.

## Настройка ЕПОЗ

1. На машине сборки согласуйте Microsoft EULA и в локальном .env задайте EPOZ_ACCEPT_ODBC_EULA=Y перед сборкой общего образа app/worker (Debian 12). По умолчанию N, образ без драйвера. Изменение флага на уже установленном сервере требует пересборки. Для офлайн-сервера соберите полный пакет через `bash scripts/offline/build-bundle.sh` и установите по docs/install-offline.md. Обновления только исходного кода на старом образе недостаточно. В офлайне драйвер, unixODBC, pyodbc и OCR уже находятся в образе.
2. Заполните обычный .env по .env.example. Установите EPOZ_INTEGRATION_ENABLED=true, EPOZ_INTEGRATION_PUBLIC_URL=https://epoz.example.kz (только origin), EPOZ_INTEGRATION_TOKEN (случайный секрет не менее 32 байт), EPOZ_USE_LLM=true. Только после согласования доступа к закрытым пунктам задайте EPOZ_INTEGRATION_ALLOW_QUOTES=true. Для диагностики временно включайте EPOZ_INTEGRATION_INSPECT=true. Обновляйте токен согласованно на сервере-посреднике и в .env с пересозданием контейнеров.
3. Задайте EPOZ_MSSQL_CONNECTION_STRING в одинарных кавычках одной строкой. Шаблон `DRIVER={ODBC Driver 18 for SQL Server};SERVER=<dns>;DATABASE=factory;UID=<login>;PWD=<secret>;Encrypt=yes;TrustServerCertificate=no;`. Установите доверенный CA в образ, разрешите сетевое соединение из worker и для диагностики из app. Учётной записи нужны подключение к factory и EXECUTE на указанную процедуру. Согласуйте с DBA, что id_dokum совпадает с ID пакета, id уникален и возврат 0 означает успех. Пустая выдача и ненулевой код прекращают обработку.
4. Таймауты EPOZ_MSSQL_CONNECT_TIMEOUT=10 и EPOZ_MSSQL_QUERY_TIMEOUT=60 заданы в секундах. Сроки EPOZ_INTEGRATION_TICKET_TTL_SECONDS=120, EPOZ_INTEGRATION_SESSION_TTL_SECONDS=86400. Лимиты CHECK_MAX_FILES=20, CHECK_MAX_FILE_MB=100 и EPOZ_INTEGRATION_MAX_MB=300. Драйвер получает один BLOB целиком до проверки его размера. Для жёсткого предела памяти ограничьте размер и на стороне процедуры.
5. Для сетевой установки запустите `docker compose up -d --build` из корня проекта с настроенными сертификатами. Контейнер migrate применит 0014. Проверьте `docker compose ps`, активную редакцию ЕПОЗ и доступность локальной модели Ollama. После запуска примера сравните документы с АРМ. Для 71261 ожидались шесть PDF. Убедитесь в правильности ролей, победителя и цитат.
6. Работает штатный планировщик worker. После завершения записи хранятся минимум срок сессии с последней активности и до истечения разрешений. Перед откатом на 0013 остановите новые запуски и дождитесь очистки интеграционных проверок. Миграция намеренно откажется от отката при наличии таких записей.

## Корпоративный справочник ЕНС

Для ручной загрузки и АРМ используется общий обработчик проверки. После разбора документов,
OCR и определения ролей правило 2.4 обрабатывает строки договора, ТЗ и конкурентного листа.
Сохраняется действующее условие применимости для поставки товара по 6.6.2(39).
Если пояснительная записка или предмет не позволяют установить основание, нужно уточнение.
Сама таблица ЕНС не определяет утверждённый перечень обязательности для 2.2.
Пункт 2.3 проверяет наличие кода и названия в договоре. Пункт 2.1 использует локальную
редакцию ОКПД2. Отсутствие связи в ЕНС не доказывает отсутствие кода в классификаторе.

В существующем .env задайте отдельную строку подключения EPOZ_ENS_MSSQL_CONNECTION_STRING
с ODBC Driver 18 for SQL Server. Например:

```dotenv
EPOZ_ENS_MSSQL_CONNECTION_STRING='DRIVER={ODBC Driver 18 for SQL Server};SERVER=tcp:<сервер>,1433;DATABASE=KODIFIKATORS;UID=<логин>;PWD=<пароль>;Encrypt=yes;TrustServerCertificate=no;'
```

EPOZ_MSSQL_CONNECTION_STRING по-прежнему используется для factory и Delphi.
Для учётной записи ЕНС нужны только доступ к KODIFIKATORS и SELECT на [KODIFIKATORS].[dbo].[K_ЕНС].
Если новая строка не задана, сверка ЕНС требует ручной проверки, без обращения к factory.
Дополнительные права записи не нужны.
EPOZ_MSSQL_CONNECT_TIMEOUT и EPOZ_MSSQL_QUERY_TIMEOUT задают секунды (10 и 60 по умолчанию).
Не публикуйте .env и каталоги резервных копий. После ручного изменения настроек пересоздайте
app и worker с флагами --no-build --pull never.

- ens.py выполняет в потоке параметризованный SELECT DISTINCT TOP (21) по коду ЕНС,
  при его отсутствии по краткому или полному названию. Для обратного поиска доступны
  поля okpd и okved. Повторные запросы внутри проверки используют кеш. При нескольких
  вариантах или достижении лимита запись автоматически не выбирается.
- Строки других документов связываются с одной строкой договора по коду, а при его
  отсутствии по нормализованному названию. При EPOZ_USE_LLM=true модель может выделить
  дословные фрагменты нетабличного текста и оценить смысл названий. Коды извлекает программа.
- 2.4.1 проверяет код, 2.4.2 название, 2.4.4 ОКПД2, 2.4.5 ОКВЭД2. Отдельно сравнивается
  указанный НТД. Пункт 2.4.3 сверяет единицу измерения позиции с полем ЕдиницыИзмерения
  справочника. Отдельная карточка не требуется. Эквивалентные сокращения (шт. и штука)
  совпадают; разные единицы требуют проверки акта альтернативных единиц. Пустое значение
  в документе или справочнике означает недостаточно данных.
  Локальный ОКВЭД2 даёт дополнительную проверку. Расхождение в распознанном скане
  требует уточнения. При ошибке подключения, прав или таймауте сверка получает manual.
- Результаты сохраняются в check_results.details. В интерфейсе раскройте 2.4.
  В ответе API для той же проверки results[].items содержит пояснения, values.ens[]
  содержит observed, related, reference, source и checks. Прежние поля сохранены.

## Установка обновления ЕНС

Для работающей установки rag на Windows с Docker Linux amd64, штатными томами, уже
загруженными моделями, PostgreSQL и Ollama. Сохраните прежние образы до приёмки.
Распакуйте ZIP в отдельную папку, где лежат VERSION, images.tar и SHA256SUMS.
Из каталога прежней установки в PowerShell выполните

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File C:\epoz-update\scripts\offline\update.ps1 -Bundle C:\epoz-update
docker compose ps
docker compose exec worker python -c "import pyodbc; print(pyodbc.drivers())"
```

Для CPU добавьте -CpuOnly к первой команде. Установщик сверяет SHA-256, тома и модели,
загружает образы, создаёт backup-*, сохраняет дамп и документы, закрепляет тег в Compose,
оставляет исходный .env без изменений и запускает Alembic до старта приложения.
Новых миграций для ЕНС нет. Проверьте /api/health/ready, наличие ODBC Driver 18,
историю проверок и одну известную позицию через загрузку и АРМ. Сравните с карточкой.
В тестовой копии измените только ОКПД2 и убедитесь, что 2.4.4 показывает расхождение.

## Откат обновления ЕНС

При переходе с предыдущей версии той же схемы остановите app, worker и proxy,
верните docker-compose.yml и прежний docker-compose.cpu.yml (если был) из backup-*.
Проверьте теги через docker compose config --images и выполните
`docker compose up -d --no-build --pull never` с прежним набором файлов Compose.
Проверьте готовность и историю. Не удаляйте тома. Если при обновлении более старой
установки изменилась схема, до старта прежнего кода восстановите database.dump через
pg_restore в отдельную пустую БД, проверьте её и согласованную копию documents.tar
с администратором. Сохраните текущие данные до переключения.
