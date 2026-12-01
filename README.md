# Collaborative Pixel Canvas

A FastAPI collaborative canvas with a Docker Compose coordinator and three shard services. The browser talks only to the coordinator. Stage 3A routes each draw to the deterministic tile owner's shard, where the current pixel colour and session owner are stored in that shard's SQLite database.

For the current system diagram and consistency boundaries, see [ARCHITECTURE.md](ARCHITECTURE.md). For the student-oriented file/function walkthrough and reproducible demonstrations, see [FOLLOW_ALONG.md](FOLLOW_ALONG.md).

The coordinator stores sessions, tile ownership, transfer progress, and durable Clear intents in SQLite; each shard stores pixels, per-tile ordered draw/Clear history, and idempotent Clear participant records in its own SQLite volume. A Clear receives a sequence in each affected tile only after every shard has committed the pixel deletion; this prevents a partially committed Clear from appearing as completed history. Tile migration restores its snapshot and replays later per-tile events, including Clear. Interrupted transfers and Clears resume automatically. Clear is recoverable, but not atomic across independent shard databases. The isolated `./scripts/test-all.sh` command runs unit, real-container, and browser tests.

WebSocket snapshots include current pixels and durable per-tile sequence positions. Draw and Clear updates carry the positions they advance. The browser ignores duplicate events and reconnects for a fresh snapshot when it detects a gap, so missed updates and coordinator restarts recover from current shard state. Ordering remains per tile; the system makes no total-order claim across tiles. See [ORDERED_OPERATIONS.md](ORDERED_OPERATIONS.md) and [FOLLOW_ALONG.md](FOLLOW_ALONG.md#browser-disconnect-and-resynchronization-priority-2) for the protocol and manual Windows checks.

Shards can save durable per-tile snapshots and restore them by replaying later draw, Clear, draw-Undo, and Clear-Undo operations. The coordinator exposes a placement-independent SHA-256 hash over visible colors at `GET /hash`. Each session has a rolling stack of up to ten undoable logical actions. New actions evict the oldest still-undoable entry; completed/evicted actions remain in the durable operation log. Clear is one undo action, and its compensation restores only pixels without a later per-tile write. A multi-shard Clear undo is recoverable but not atomic. The coordinator journal provides global ordering and historical hash replay; `/admin/timelapse` renders replayed frames by global commit position. See [FOLLOW_ALONG.md](FOLLOW_ALONG.md#undo-durable-tile-snapshots-replay-and-hashes) for PowerShell verification commands.

## Submission verification status (1 December 2026)

The current non-Docker Python run passed 98 tests, skipped 1, and deselected 6 Docker/browser integration tests; the focused recovery, migration, and global-history/checkpoint set passed 75. Previous runtime verification reported three isolated fault-recovery tests and six browser tests passing, and demonstrated fourth-shard registration, migration to epoch 2, stale-epoch rejection, and shard restart persistence. In this audit, the coordinator API reported all three configured shards healthy and shard-4 registered and healthy; draw/read/hash/Undo smoke checks restored the original canvas hash. Docker Desktop denied CLI access to its Linux daemon, so this audit could not independently inspect container health, named-volume attachments, or network membership. The new global-position timelapse browser test is opt-in and writes a checkpoint and history events; it has not been run in this session.

The coordinator now records Draw, Clear, and Undo in one durable commit order after validating the affected shard receipts. `GET /admin/history` exposes these logical events with their global commit positions and independent per-tile cursors. `POST /admin/checkpoints` captures a coordinated whole-canvas baseline while the single coordinator write lock is held; its manifest and pixel data are stored in the coordinator SQLite database, alongside verified per-shard snapshot references. `POST /admin/history/verify` replays from that baseline through a selected global commit position and can compare the result with a supplied reference hash. `POST /admin/checkpoints/restore` preflights both global history and per-tile log suffixes, persists a recovery plan, blocks canvas reads and writes during restore, and verifies the recovered hash before releasing the barrier. Historical verification starts at a completed coordinated baseline; earlier shard-only history is not retroactively assigned a global order. These paths depend on durable coordinator and shard volumes, one coordinator process, and writes going through the coordinator. They are implemented but have not been verified in a live Docker run; direct shard writes bypass the coordinator order.

The repository includes an untested Caddy public-proxy configuration in `docker-compose.public.yml`. It blocks `/admin` routes and does not publish the coordinator port. No public deployment or endpoint has been verified.

## Requirements

- Docker Desktop for Windows with the WSL2 backend enabled (or Docker Engine and Compose v2 on macOS/Linux).
- Python 3.11+ for local development and tests.
- A modern browser.

On Windows, install/start Docker Desktop and wait until its engine is running. The Compose files build Linux containers and use a named bridge network; no Linux shell is needed for the normal PowerShell workflow.

## Start with Docker Compose

From the repository root in PowerShell:

```powershell
Copy-Item .env.example .env
# Set a private, non-empty ADMIN_TOKEN in the ignored .env file before using admin APIs.
docker compose up --build
```

The first build downloads the Python base image and dependencies. The coordinator is available at:

- Canvas: <http://localhost:8000/>
- API docs: <http://localhost:8000/docs>
- Coordinator health: <http://localhost:8000/health>
- Admin health dashboard: <http://localhost:8000/admin/fault-demo>

Only port 8000 is published to the host. The coordinator reaches shards over Compose DNS at `http://shard-1:8001`, `http://shard-2:8002`, and `http://shard-3:8003` on the private `canvas-net` bridge network.

Useful PowerShell commands:

```powershell
docker compose ps
docker compose logs -f coordinator
docker compose logs -f shard-1
docker compose logs -f shard-2
docker compose logs -f shard-3
docker compose stop shard-2
docker compose start shard-2
docker compose restart shard-1
```

Stopping the project while keeping data:

```powershell
docker compose down
```

This preserves `shard1_data`, `shard2_data`, and `shard3_data`. To intentionally erase all development shard data, run `docker compose down -v`; this permanently deletes those named volumes.

## Verify health and persistence

`GET /admin/shards` makes concurrent HTTP health requests to every configured shard. It requires `X-Admin-Token` and includes shard URLs and membership in its response. The local fault dashboard sends the token entered in its password field. An unavailable service is reported as `unavailable`; it does not take down the coordinator. The coordinator's `GET /health` remains unauthenticated for health checks. Each shard's internal API includes `GET /health`, `GET /info`, `GET /records`, `GET /records/{key}`, and `POST /records`.

Shard ports are intentionally not published to the host. You can write a verification record inside shard-1 from PowerShell:

```powershell
docker compose exec shard-1 python -c "import json,urllib.request; data=json.dumps({'record_key':'demo','value':'kept'}).encode(); req=urllib.request.Request('http://127.0.0.1:8001/records',data=data,headers={'Content-Type':'application/json'},method='POST'); print(urllib.request.urlopen(req).read().decode())"
docker compose restart shard-1
docker compose exec shard-1 python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8001/records/demo').read().decode())"
```

The record should remain after the restart. Each Compose service mounts a different named volume at `/data`; the databases are not shared. Container recreation also keeps the named volume unless you remove it with `down -v`.

`POST /admin/hash/verify` checks a supplied reference SHA-256 against the current reconstructed canvas. Send `X-Admin-Token: <ADMIN_TOKEN>` and JSON `{"expected_hash":"<64 hexadecimal characters>"}`. The response includes `expected_hash`, `computed_hash`, and `matches`; an unavailable shard returns `503` rather than verifying a partial canvas. This verifies current visible state only. It does not independently prove that a historical timelapse is correct.

`POST /admin/replay/verify` (also protected by `X-Admin-Token`) reconstructs per-tile history prefixes and compares their assembled visible colors with a reference SHA-256. With no `checkpoint`, it uses each initialized tile's current owner, ownership epoch, and last sequence. To select cuts explicitly, send `{"expected_hash":"<64 hexadecimal characters>","checkpoint":{"tile-00-00":{"epoch":2,"sequence":14}}}`; the checkpoint must include every currently initialized tile, with a cut for each one. The response contains `computed_hash`, `expected_hash`, `matches`, `pixels`, and mismatch `tile_context`. The coordinator uses the latest durable tile snapshot at or before each cut, then requires a contiguous operation-log suffix; if there is no snapshot it replays from sequence 1, and an incomplete/malformed history is rejected with `409`. An unavailable shard returns `503` and no partial hash is accepted. `GET /tiles/{tile_id}/snapshots` exposes read-only snapshot baselines for this reconstruction.

Per-tile replay still validates independent tile cuts and does not infer ordering across tiles. For globally ordered frames, use the coordinator journal: create a checkpoint, then call `POST /admin/history/verify` with its `checkpoint_id`, optional `through_position`, and optional `expected_hash`. The response gives the replayed and current hashes and the exact global position used. A commit position orders one coordinator-accepted logical action; its `positions` array records the local sequence advanced on each affected tile. A multi-shard Clear or Clear Undo is one logical event with several tile cursors. A complete checkpoint is published only after its per-tile snapshots and manifest have been verified. The local browser player at `/admin/timelapse` renders frames by global commit position using `GET /admin/checkpoints/{checkpoint_id}/frame?through_position=N`; its API requires `X-Admin-Token`. Frames before the selected checkpoint are unavailable, and a pending or incomplete journal is rejected rather than presented as a complete replay.

The separate local fault and recovery dashboard is at `/admin/fault-demo`. It calls the shard health, checkpoint, hash, registration, and transfer APIs; actual service failure demonstrations still use the isolated `scripts/test-fault-injection.ps1` workflow. Both admin pages are for local demonstration use. The public proxy configuration below blocks every `/admin` route.

To recover the latest state from a coordinated baseline, first obtain the expected hash from a trusted reference, then send `checkpoint_id`, `expected_hash`, and a caller-generated `recovery_id` to `POST /admin/checkpoints/restore`. Poll `GET /admin/checkpoint-recoveries/{recovery_id}` if the request is interrupted. An active recovery barrier remains in place until every tile restore and the final canvas hash comparison succeed. This requires the coordinator SQLite volume and the current owners' complete per-tile operation logs to remain durable; it does not support multiple coordinators or writes sent directly to shards.

## Register a shard at runtime

Start the shard service with its own durable database and an ID that is not in the coordinator's configured `SHARD_IDS`. The service must be reachable from the coordinator. Register it without restarting the coordinator:

```powershell
$body = @{ shard_id = "shard-4"; base_url = "http://shard-4:8004" } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri http://localhost:8000/admin/shards/register `
  -Headers @{ "X-Admin-Token" = $env:ADMIN_TOKEN } `
  -ContentType "application/json" -Body $body
```

Registration checks `/health` and `/info` and requires both to report the requested `shard_id`. The coordinator stores the member ID and URL in its SQLite database. Repeating registration with the same URL is idempotent; a conflicting URL or configured member ID is rejected. `GET /admin/shards` labels entries as `configured`, `registered`, or `health_only`.

`SHARD_IDS` remains the fixed initial-placement set. Registration does not remap tiles or automatically rebalance them. Use the existing admin tile transfer route to move selected tiles to a registered member; ownership and epochs remain per tile. Tile writes pause briefly during fenced cutover, and shard removal or automatic balancing is not implemented. The registry survives coordinator restarts as long as its SQLite database is retained.

The optional `docker-compose.fourth-shard.yml` defines an isolated fourth shard with its own named volume. With the normal Compose stack running, set `CANVAS_NETWORK` to that stack's actual network name (the default project currently uses `collaborativepixelcanvas_canvas-net`), then start it in a separate Compose project:

```powershell
$env:CANVAS_NETWORK = "collaborativepixelcanvas_canvas-net"
docker compose -p canvas-fourth-shard-demo -f docker-compose.fourth-shard.yml up --build -d
```

Its coordinator URL is `http://shard-4:8004`. Register it using the endpoint above, then transfer a selected tile with `POST /admin/tiles/{x}/{y}/transfer?destination=shard-4` and `X-Admin-Token`. This configuration has passed static Compose validation; its service startup, registration, migration, and recovery have not been demonstrated. Stop only this service project with `docker compose -p canvas-fourth-shard-demo -f docker-compose.fourth-shard.yml down`; do not add `-v` if its volume data should remain.

### Preparing a public web proxy

`docker-compose.public.yml` adds Caddy as the only published web service and removes the coordinator's host port. Set `PUBLIC_DOMAIN` to a hostname whose DNS points to this host, then use the normal Compose file plus the public override. Caddy serves the canvas through HTTPS and responds `404` to `/admin` and `/admin/*`. This is configuration only: it has not been started, deployed, or tested against a public hostname. Do not publish port 8000 separately.

## Tests

On macOS or Linux, with Python 3.12 and Docker running, the full unit, Docker, and Chromium suite runs from one command:

```sh
./scripts/test-all.sh
```

The script installs test dependencies in `.venv`, starts a separate temporary Compose project, and removes its containers and volumes afterward. Port 8000 must be free; stop the normal canvas with `docker compose down` first. The first run downloads dependencies and Chromium.

Install dependencies and run the unit suite from the repository root:

```powershell
python -m pip install -r requirements.txt
python -m pytest -q tests -p no:cacheprovider
```

The ordinary suite contains mocked coordinator-health tests and local shard-app tests. Real-container integration tests are separate. Start Compose in another terminal, then run:

```powershell
$env:RUN_DOCKER_INTEGRATION = "1"
python -m pytest -q tests/integration -p no:cacheprovider
Remove-Item Env:RUN_DOCKER_INTEGRATION
```

The integration test checks actual Docker DNS health results and distinct mounted volume names. It creates two independent browser sessions, connects both to WebSockets, checks their shard-backed initial snapshots, routes a draw at `(25, 0)` to `tile-00-01` on shard-2, verifies the shard record and coordinator state, checks shard-1 rejects that tile, and confirms both sessions receive each other's draw updates. It restores any existing pixel records at its test coordinates and clears its session-owned writes. It also checks infrastructure-record isolation and persistence across `docker compose restart shard-1`.

The real-container integration tests call admin APIs. Set `ADMIN_TOKEN` in `.env`, then load that same value into the current PowerShell process without printing it before running the tests:

```powershell
$tokenLine = Get-Content .env | Where-Object { $_ -match '^ADMIN_TOKEN=' } | Select-Object -First 1
$env:ADMIN_TOKEN = $tokenLine.Substring('ADMIN_TOKEN='.Length)
```

Docker recovery integration tests require disposable Compose data. Run them with `scripts/test-fault-injection.ps1`; it creates a uniquely named Compose project with separate volumes, a random host port, and a temporary admin token. It runs the recovery hash verification test (including shard and coordinator restarts and an unavailable-shard check) plus the two transfer recovery tests, then removes only that generated project and its volumes, even if a test fails. All Compose lifecycle commands specify the generated project and both Compose files; the normal canvas project and its volumes are not touched.

Browser tests use Playwright Chromium and restart the coordinator and shard-2. The timelapse test also requires `ADMIN_TOKEN` in both the coordinator environment and the test process; it creates a coordinated checkpoint and several global operations. Run the suite only against a fresh, disposable Compose project with port 8000 free. Before opening the browser, its fixture checks the coordinator container's Compose project label and port mapping. The project-name prefix and unique Compose project below keep its services and volumes separate from the normal canvas:

```powershell
python -m pip install playwright==1.65.1
python -m playwright install chromium
$env:COMPOSE_PROJECT_NAME = "canvas-timelapse-$([Guid]::NewGuid().ToString('N'))"
$env:ADMIN_TOKEN = "browser-$([Guid]::NewGuid().ToString('N'))"
$env:RUN_BROWSER_INTEGRATION = "1"
$testExitCode = 1
try {
    docker compose up --build -d
    if ($LASTEXITCODE -ne 0) { throw "Disposable browser stack failed to start." }
    python -m pytest -q tests/browser -p no:cacheprovider
    $testExitCode = $LASTEXITCODE
}
finally {
    docker compose down --volumes --remove-orphans
    Remove-Item Env:COMPOSE_PROJECT_NAME, Env:ADMIN_TOKEN, Env:RUN_BROWSER_INTEGRATION
}
if ($testExitCode -ne 0) { throw "Browser tests failed with exit code $testExitCode." }
```

## Local development without Docker

```powershell
python -m pip install -r requirements.txt
python -m uvicorn frontend.main:app --reload
```

Open <http://127.0.0.1:8000/>. Without Compose, the authenticated shard overview at `/admin/shards` attempts the default Docker service names and reports them unavailable.

## Troubleshooting

- **`docker` is not recognized:** Install Docker Desktop, enable its WSL2 backend, start it, and reopen PowerShell.
- **Docker daemon is unavailable:** Wait for Docker Desktop to report that its engine is running, then retry `docker compose up --build`.
- **Port 8000 is busy:** Stop the process using it or change the coordinator host mapping in Compose, for example `8001:8000`, then visit `http://localhost:8001/`.
- **A shard is unavailable:** Check `docker compose ps` and `docker compose logs shard-1` (or the affected shard). The coordinator remains available while the shard is down.
- **Shard health is unavailable after startup:** Allow a few seconds for health checks; inspect the shard logs and `/admin/shards`. Service-to-service URLs must use Compose service names, not host `localhost`.
- **Records disappear:** Confirm you used `docker compose down`, not `docker compose down -v`, and that the shard is mounting its own named volume at `/data`.
