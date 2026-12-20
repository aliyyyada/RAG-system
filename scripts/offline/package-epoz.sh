#!/usr/bin/env bash
# Run in a clean checkout after the proxy and backend smoke tests.
set -euo pipefail
: "${APP_VERSION:?version required}"
[[ "$APP_VERSION" =~ ^epoz-[a-f0-9]{40}$ ]]
mkdir update epoz-test-update
for out in update epoz-test-update; do
  cp docs/epoz-upgrade.md docs/epoz-delphi.md "$out/"
  printf '%s\n' "$APP_VERSION" > "$out/VERSION"
done
printf '%s\n' "rag/backend:$APP_VERSION" "rag/proxy:$APP_VERSION" > update/images.txt
docker save -o update/images.tar "rag/backend:$APP_VERSION" "rag/proxy:$APP_VERSION"
cat > update/compose.epoz-images.yml <<YAML
services:
  app:
    image: rag/backend:$APP_VERSION
    pull_policy: never
  worker:
    image: rag/backend:$APP_VERSION
    pull_policy: never
  migrate:
    image: rag/backend:$APP_VERSION
    pull_policy: never
  proxy:
    image: rag/proxy:$APP_VERSION
    pull_policy: never
YAML
sed "s/__EPOZ_VERSION__/$APP_VERSION/g" scripts/offline/compose.epoz-existing.yml > update/compose.epoz-existing.yml
cp scripts/offline/check-epoz-existing.py docs/epoz-existing.md update/
docker compose --project-directory . -p rag-epoz -f update/compose.epoz-existing.yml --profile maintenance config --format json |
  python3 scripts/offline/verify-epoz-existing.py "$APP_VERSION"
git archive HEAD backend/app backend/epoz backend/fakes backend/migrations backend/alembic.ini backend/pyproject.toml backend/requirements.txt backend/requirements-nodeps.txt | tar -xf - -C epoz-test-update
cp scripts/offline/compose.epoz-test.yml epoz-test-update/
mkdir -p epoz-test-update/frontend/dist
container=$(docker create "rag/proxy:$APP_VERSION")
trap 'docker rm "$container" >/dev/null' EXIT
docker cp "$container:/usr/share/nginx/html/." epoz-test-update/frontend/dist/
test -s epoz-test-update/frontend/dist/index.html
test -s epoz-test-update/backend/app/main.py
for out in update epoz-test-update; do
  (cd "$out" && find . -type f ! -name SHA256SUMS -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS && sha256sum --quiet -c SHA256SUMS)
done
