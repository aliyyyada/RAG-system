#!/usr/bin/env bash
# Build the small EPOZ update for installations that already have the Docker images.
set -euo pipefail

root="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
output="$(realpath -m "${1:-$root/epoz-test-update.zip}")"
stage="$(mktemp -d)"
trap 'rm -rf "$stage"' EXIT

cd "$root/frontend"
npm ci --no-audit --no-fund
npm run build
cd "$root"

package="$stage/epoz-test-update"
mkdir -p "$package/frontend"
git archive HEAD backend | tar -xf - -C "$package"
cp -R frontend/dist "$package/frontend/"
cp scripts/offline/compose.epoz-test.yml "$package/"
cp docs/epoz-test-update.md "$package/README.md"
git rev-parse HEAD > "$package/COMMIT"
(
  cd "$stage"
  zip -q -r epoz-test-update.zip epoz-test-update
)
mv "$stage/epoz-test-update.zip" "$output"
