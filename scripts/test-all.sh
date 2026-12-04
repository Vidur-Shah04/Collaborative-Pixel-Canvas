#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [[ ! -d .venv ]]; then
  python3.12 -m venv .venv
fi
.venv/bin/python -m pip install -r requirements-dev.txt

if [[ "$(uname -s)" == Linux ]]; then
  .venv/bin/python -m playwright install --with-deps chromium
else
  .venv/bin/python -m playwright install chromium
fi

.venv/bin/python -m pytest -q tests -p no:cacheprovider

# A cryptographically random project and token isolate disposable test data.
export COMPOSE_PROJECT_NAME="canvascheck-$(.venv/bin/python -c 'import secrets; print(secrets.token_hex(12))')"
export COMPOSE_FILE="docker-compose.yml"
export ADMIN_TOKEN="$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(32))')"

# Refuse to start or clean up if the generated project name is not empty.
existing_containers="$(docker compose ps --all --quiet)"
existing_volumes="$(docker volume ls --quiet --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME")"
existing_networks="$(docker network ls --quiet --filter "label=com.docker.compose.project=$COMPOSE_PROJECT_NAME")"
if [[ -n "$existing_containers" || -n "$existing_volumes" || -n "$existing_networks" ]]; then
  echo "Generated Compose project is not empty; refusing to touch it" >&2
  exit 1
fi

cleanup_required=1
cleanup() {
  if [[ "$cleanup_required" == "1" ]]; then
    docker compose down --volumes --remove-orphans
  fi
}
trap cleanup EXIT
docker compose up --build -d
for attempt in {1..30}; do
  if .venv/bin/python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/state', timeout=2)" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
.venv/bin/python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/state', timeout=2)"
RUN_DOCKER_INTEGRATION=1 RUN_FAULT_INJECTION=1 .venv/bin/python -m pytest -q tests/integration -p no:cacheprovider
RUN_BROWSER_INTEGRATION=1 .venv/bin/python -m pytest -q tests/browser -p no:cacheprovider
