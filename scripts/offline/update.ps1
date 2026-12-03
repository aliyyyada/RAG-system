# Run from the existing installation with -Bundle pointing to the new bundle.
param([Parameter(Mandatory=$true)][string]$Bundle, [switch]$CpuOnly)
$ErrorActionPreference = "Stop"
$Bundle = (Resolve-Path $Bundle).Path
$Root = (Get-Location).Path
function D { & docker @args; if ($LASTEXITCODE -ne 0) { throw "Docker failed: $args" } }
if (!(Test-Path .env) -or !(Test-Path docker-compose.yml)) { throw "Run from the existing installation directory." }
if ($Root -eq $Bundle) { throw "Keep the new bundle separate from the existing installation." }
foreach ($line in Get-Content (Join-Path $Bundle SHA256SUMS)) {
  $hash,$file = $line -split "\s+",2
  if ((Get-FileHash (Join-Path $Bundle $file.Trim().TrimStart("*"))).Hash -ne $hash) { throw "Checksum mismatch: $file" }
}
$version = (Get-Content (Join-Path $Bundle VERSION)).Trim()
if ($version -notmatch '^[a-zA-Z0-9_][a-zA-Z0-9_.-]*$') { throw "Invalid version" }
$old = D compose config --format json | Out-String | ConvertFrom-Json
if ($old.name -ne "rag") { throw "Unexpected Compose project; manual migration required." }
foreach ($pair in @(@("postgres","/var/lib/postgresql/data","rag_pgdata"),@("ollama","/root/.ollama","rag_ollama_models"),@("app","/data/documents","rag_documents"),@("app","/models/reranker","rag_reranker_model"))) {
  $id = D compose ps -q $pair[0]
  if (!$id) { throw "Start the existing installation first: $($pair[0])" }
  $mounts = D inspect --format '{{json .Mounts}}' $id | ConvertFrom-Json
  if (!($mounts | Where-Object { $_.Destination -eq $pair[1] -and $_.Name -eq $pair[2] })) { throw "Unexpected volume: $($pair[2])" }
}
$models = D compose exec -T ollama ollama list | Out-String
foreach ($model in @($old.services.app.environment.LLM_MODEL,$old.services.app.environment.LLM_FALLBACK_MODEL,$old.services.app.environment.EMBEDDING_MODEL)) {
  if (!$model -or $models -notmatch ("(?m)^"+[regex]::Escape($model)+"(?::latest)?\s")) { throw "Missing configured model: $model" }
}
if ($old.services.app.environment.RERANKER -eq "onnx") {
  D compose exec -T app sh -c 'test -n "$(find /models/reranker -name "*.onnx" -print -quit)"'
}
$backup = Join-Path $Root ("backup-" + (Get-Date -Format yyyyMMdd-HHmmss))
New-Item -ItemType Directory $backup | Out-Null
Copy-Item .env,docker-compose.yml $backup
if (Test-Path docker-compose.cpu.yml) { Copy-Item docker-compose.cpu.yml $backup }
if (Test-Path certs) { Copy-Item certs $backup -Recurse }
D load -i (Join-Path $Bundle images.tar)
foreach ($img in Get-Content (Join-Path $Bundle images.txt)) {
  if ((D image inspect --format '{{.Architecture}}' $img) -ne "amd64") { throw "Wrong architecture: $img" }
}
# Preserve existing database and Ollama image versions; do not silently upgrade infrastructure.
$envText = Get-Content .env -Raw
if ($envText -match '(?m)^APP_VERSION=') { $envText = $envText -replace '(?m)^APP_VERSION=.*$',"APP_VERSION=$version" }
else { $envText += "`r`nAPP_VERSION=$version`r`n" }
if ($envText -notmatch '(?m)^EXTERNAL_SEARCH_API_KEY=') { $envText += "`r`nEXTERNAL_SEARCH_API_KEY=`r`n" }
if ($envText -notmatch '(?m)^EXTERNAL_SEARCH_LIMIT=') { $envText += "`r`nEXTERNAL_SEARCH_LIMIT=50`r`n" }
$stage = Join-Path $backup "candidate"
New-Item -ItemType Directory $stage | Out-Null
Copy-Item (Join-Path $Bundle docker-compose.yml),(Join-Path $Bundle docker-compose.cpu.yml) $stage
[IO.File]::WriteAllText((Join-Path $stage ".env"),$envText,(New-Object Text.UTF8Encoding($false)))
$next = D compose --project-directory $stage -f (Join-Path $stage docker-compose.yml) config --format json | Out-String | ConvertFrom-Json
foreach ($svc in @("postgres","ollama")) {
  if ($old.services.$svc.image -ne $next.services.$svc.image) { throw "Infrastructure image changed ($svc); manual compatibility review required." }
}
foreach ($svc in @("app","proxy","postgres","ollama")) { D image inspect $next.services.$svc.image | Out-Null }
if (!$CpuOnly) {
  & docker run --rm --pull never --gpus all --entrypoint nvidia-smi $old.services.ollama.image
  if ($LASTEXITCODE -ne 0) { $CpuOnly = $true }
}
D compose stop app worker proxy
if ($old.services.PSObject.Properties.Name -contains "fake-service") { D compose stop fake-service }
try {
  $db = $old.services.postgres.environment
  D compose exec -T postgres pg_dump -U $db.POSTGRES_USER -d $db.POSTGRES_DB -Fc -f /tmp/rag-update.dump
  D compose exec -T postgres pg_restore -l /tmp/rag-update.dump | Out-Null
  D compose cp postgres:/tmp/rag-update.dump (Join-Path $backup database.dump)
  D compose exec -T postgres rm /tmp/rag-update.dump
  D compose run --rm --no-deps --no-build --pull never --user 0 -v "${backup}:/backup" --entrypoint tar app -C /data/documents -cf /backup/documents.tar .
  Copy-Item (Join-Path $stage docker-compose.yml),(Join-Path $stage docker-compose.cpu.yml),(Join-Path $stage .env) $Root -Force
  $compose = @("compose","-f","docker-compose.yml")
  if ($CpuOnly) { $compose += @("-f","docker-compose.cpu.yml") }
  D @compose up -d --no-build --pull never --force-recreate migrate
  D @compose up -d --no-build --pull never
  $scheme = if ($next.services.proxy.environment.PLAIN_HTTP -eq "true") {"http"} else {"https"}
  $port = ($next.services.proxy.ports | Where-Object {$_.target -eq $(if ($scheme -eq "http") {80} else {443})} | Select-Object -First 1).published
  for ($i=0;$i -lt 60;$i++) {
    $body = & curl.exe -sk --max-time 3 "${scheme}://localhost:${port}/api/health/ready"
    if ($LASTEXITCODE -eq 0 -and $body -match '"status"\s*:\s*"ready"') { Write-Host "Updated. Backup: $backup"; exit 0 }
    Start-Sleep 5
  }
  throw "Health check timed out"
} catch {
  Write-Warning "Update interrupted. Backup: $backup. Do not delete volumes or restart old code against a migrated database. Review logs and restore database/configuration if required."
  throw
}
