# Collaborative Pixel Canvas

A real-time collaborative pixel canvas backed by a coordinator and independently
stored shards. The canvas is 1000 x 1000 logical pixels, divided into 25 x 25
tiles (40 x 40 tiles total). A browser sends updates only to the coordinator;
the coordinator routes each tile operation to its current owner shard and
broadcasts committed updates to connected browsers.

The project is intended as a local distributed-systems demonstration. Docker
Compose runs separate service containers and storage volumes on one host; it
does not simulate independent physical machines or networks.

## Features

- Shared canvas with click/tap drawing, zoom, HEX colour entry, and live
  WebSocket updates.
- Deterministic initial tile placement across the configured shard IDs.
- Per-tile ordering, duplicate-operation handling, and snapshot resynchronization
  when a browser reconnects or detects a sequence gap.
- Session-scoped Undo (up to ten available actions), including Clear Undo.
- Per-shard SQLite pixel and operation history, snapshots, ownership epochs,
  and durable migration/recovery records.
- Coordinator history and coordinated checkpoints for global-position
  verification and the historical frame player.
- Admin-protected shard status, checkpoint, hash verification, registration,
  and tile-transfer APIs.
- Optional isolated Docker integration and Chromium browser test workflows.

For detailed protocol and consistency boundaries, see
[ARCHITECTURE.md](ARCHITECTURE.md) and
[ORDERED_OPERATIONS.md](ORDERED_OPERATIONS.md). The student-oriented walkthrough
is in [FOLLOW_ALONG.md](FOLLOW_ALONG.md).

## Architecture

```text
Browser
  | HTTP / WebSocket
  v
Coordinator (FastAPI, host port 8000)
  | private Compose network
  +--> shard-1 (FastAPI, internal port 8001, SQLite volume)
  +--> shard-2 (FastAPI, internal port 8002, SQLite volume)
  +--> shard-3 (FastAPI, internal port 8003, SQLite volume)
```

- **Coordinator:** serves the canvas and browser APIs, tracks session and tile
  ownership metadata, routes operations to tile owners, coordinates multi-shard
  actions, and publishes committed WebSocket events. Its SQLite database is
  stored at `/data/ownership.sqlite3`.
- **Shards:** each owns a separate SQLite database at `/data/shard.sqlite3`.
  Shards store pixel state and per-tile operation history, and provide health,
  snapshot, recovery, and migration APIs on the private Compose network.
- **Initial placement:** the configured `SHARD_IDS` determine deterministic
  modulo placement. Registering another shard does not remap tiles; moving a
  tile requires an explicit transfer.
- **Ordering:** each tile has its own epoch and sequence. Coordinator-accepted
  Draw, Clear, and Undo actions also receive global commit positions for
  history replay. Do not infer cross-tile order from timestamps or tile
  sequences.

The repository root contains the Compose files and environment template;
`frontend/`, `shard/`, and `shared/` contain application code; `docker/`
contains the service Dockerfiles; and `tests/` and `scripts/` contain automated
checks and isolated test runners.

## Technologies and prerequisites

- Docker Desktop for Windows with the WSL 2 backend, and Docker Compose v2.
- Python 3.12 for local development and tests (the container images and CI use
  Python 3.12).
- A modern browser. Chromium is required only for the optional browser tests.

The application containers install their Python dependencies from
`requirements.txt`. Development and browser-test dependencies are listed in
`requirements-dev.txt`.

## Windows setup

1. Install and start Docker Desktop. Confirm Docker is using Linux containers
   and that its engine is running.
2. From PowerShell, change to the extracted project root.
3. Copy the example environment file and edit the local copy:

   ```powershell
   Copy-Item .env.example .env
   notepad .env
   ```

4. Set a private, unpredictable `ADMIN_TOKEN` in `.env`. Keep `.env` local and
   do not commit or share it. The example intentionally contains no token.
5. Start the application as described below.

For Python tests or local development, create a virtual environment and install
the development dependencies:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

Docker-only startup does not require a host Python installation.

## Environment configuration

`.env.example` is the configuration template loaded by Docker Compose after
being copied to `.env`. Do not put credentials in the example file.

| Variable | Purpose |
| --- | --- |
| `ADMIN_TOKEN` | Shared secret required by protected admin APIs. Set a private value; an empty value leaves those APIs unavailable. |
| `SHARD_IDS` | Comma-separated initial shard IDs. The default configuration uses `shard-1,shard-2,shard-3`. |
| `SHARD_URLS` | Optional comma-separated `id=http(s)://host:port` overrides. The defaults resolve to the Compose shard service names. |
| `SESSION_COOKIE_SECURE` | Set to `true` when serving the app over HTTPS. Keep `false` for the default local HTTP setup. The public Compose override sets it to `true`. |
| `PUBLIC_DOMAIN` | Required only when using `docker-compose.public.yml`; set it to a hostname whose DNS points to this host. |
| `CANVAS_NETWORK` | Required only for the optional fourth-shard Compose file; it must name an existing Compose network. |

Keep the configured shard IDs and URLs consistent with the services you run.
The standard Compose project starts the three default shards.

## Start with Docker Compose

Run from the project root in PowerShell:

```powershell
docker compose up --build -d
docker compose ps
```

The first build downloads the Python base image and installs dependencies inside
the containers. Wait for the coordinator and all three shards to report
healthy.

- Canvas: <http://localhost:8000/>
- Coordinator API documentation: <http://localhost:8000/docs>
- Coordinator health: <http://localhost:8000/health>
- History player: <http://localhost:8000/admin/timelapse>
- Fault and recovery dashboard: <http://localhost:8000/admin/fault-demo>

Only the coordinator's port 8000 is published by the normal Compose file.
Shard ports are private to the Compose network. Useful diagnostics:

```powershell
docker compose logs -f coordinator
docker compose logs -f shard-1
docker compose logs -f shard-2
docker compose logs -f shard-3
```

## Use the application

Open the canvas URL. Choose a colour using the picker or enter a six-digit HEX
colour, then click or tap a cell. Zoom changes the displayed canvas size; it
does not change the 1000 x 1000 logical grid. **Clear my pixels** removes
pixels owned by the current browser session. **Undo** reverses an available
action from that session's history. Other connected sessions receive committed
updates over WebSockets.

The history player reconstructs frames by global commit position from a
completed coordinated checkpoint. Enter the admin token in the page to load
history. The fault and recovery dashboard also requires the token for protected
API actions and includes a confirmed **Clear entire canvas** control. This
removes pixels from all sessions and cannot be undone. Admin credentials are
sent in request headers; do not expose them or make these endpoints publicly
reachable.

For PowerShell tools that need the admin token in the process environment, load
it from `.env` without printing the value:

```powershell
$tokenLine = Get-Content .env | Where-Object { $_ -match '^ADMIN_TOKEN=' } | Select-Object -First 1
$env:ADMIN_TOKEN = $tokenLine.Substring('ADMIN_TOKEN='.Length)
```

## Run tests

From the project root, install the development dependencies as shown above.
The default test run does not start Docker services:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests -p no:cacheprovider
```

Real-container integration tests and browser tests are opt-in. On Windows, use
the isolated runners below rather than pointing tests at the normal
data-bearing Compose project.

### Optional Docker integration tests

```powershell
.\scripts\test-fault-injection.ps1
```

The runner creates a uniquely named Compose project, uses separate volumes and
a random localhost port, waits for its own services to become healthy, runs the
real-container integration suite, then removes only that generated project.
It restores the caller's process environment and does not stop or remove the
normal project.

### Optional browser tests

Install Playwright's Chromium browser once:

```powershell
.\.venv\Scripts\python.exe -m playwright install chromium
```

Then run:

```powershell
.\scripts\test-browser-isolated.ps1
```

This runner also uses a unique Compose project, its own volumes/network, and a
random host port, then cleans up only those disposable resources. The suite
covers browser synchronization, recovery, scaled pointer input, the admin
dashboard, responsive layouts, and historical playback.

On Linux or macOS, `scripts/test-all.sh` runs the unit, integration, and browser
suites in sequence. It uses host port 8000, so that port must be free; stop a
normal Compose stack with `docker compose stop` first if necessary. The Windows
isolated runners above use random host ports and can run while the normal stack
remains online.

## Stop services and preserve data

Stop containers without removing them:

```powershell
docker compose stop
```

Or remove the normal project's containers and network while retaining its
named database volumes:

```powershell
docker compose down
```

The coordinator and each shard use separate named volumes. `docker compose
down` preserves those volumes; starting the same Compose project again reuses
them. **Do not use `docker compose down --volumes` or `docker volume rm` if the
stored canvas/history data must be kept.** The isolated test scripts
intentionally use `down --volumes` only with their unique disposable project
names.

## Recovery behavior and known limitations

- A browser reconnect receives a current snapshot; it does not replay missed
  WebSocket messages. A detected per-tile sequence gap triggers resynchronization.
- Coordinator and shard records are persisted in their respective SQLite
  volumes. Interrupted transfers and pending Clear/Undo work have recovery
  records and can be retried after service recovery; pending operations may
  block later writes until they resolve. Multi-shard Clear and Clear Undo are
  recoverable but **not atomic** across shard databases.
- The coordinator is a single process and a single point of failure. WebSocket
  fan-out is not shared across multiple coordinator processes.
- There is no automatic tile balancing or shard removal. Runtime shard
  registration and explicit tile transfer are separate from initial placement.
- Global history is available only for operations recorded through the
  coordinator and starts at a completed coordinated checkpoint. Direct shard
  writes bypass that global journal.
- `docker-compose.public.yml` is a prepared Caddy HTTPS configuration, not a
  verified public deployment. It requires `PUBLIC_DOMAIN` and blocks `/admin`
  routes. The optional fourth-shard configuration is included, but live
  registration/migration is not verified by this README.

## Optional Compose configurations

- `docker-compose.fault-isolated.yml` is used by the isolated integration and
  browser runners.
- `docker-compose.fourth-shard.yml` describes an additional shard attached to
  an existing external Compose network. It does not change initial placement
  or rebalance tiles.
- `docker-compose.public.yml` adds Caddy as the public HTTP/HTTPS proxy and
  removes direct host publication of the coordinator port. Review the
  configuration and set `PUBLIC_DOMAIN` before using it; public deployment has
  not been performed.
