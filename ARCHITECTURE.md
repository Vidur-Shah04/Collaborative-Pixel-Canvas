# Current Architecture

## Components and network topology

```mermaid
flowchart LR
    Browser[Browser: HTML and Canvas] -->|HTTP :8000| Coordinator[Coordinator FastAPI]
    Browser <-->|WebSocket /ws| Coordinator
    subgraph canvas-net[Compose bridge network]
        Coordinator -->|health and routed pixel HTTP| Shard1[shard-1 :8001]
        Coordinator -->|health and routed pixel HTTP| Shard2[shard-2 :8002]
        Coordinator -->|health and routed pixel HTTP| Shard3[shard-3 :8003]
        Shard1 --> Vol1[(shard1_data / SQLite)]
        Shard2 --> Vol2[(shard2_data / SQLite)]
        Shard3 --> Vol3[(shard3_data / SQLite)]
    end
```

Compose defines four independent Python service processes on one host: the browser-facing coordinator and three copies of one shard application. Only coordinator port 8000 is published to the host. The services share the private `canvas-net` bridge; service DNS names and internal ports are `shard-1:8001`, `shard-2:8002`, and `shard-3:8003`. `SHARD_URLS` describes service addresses; `SHARD_IDS` separately defines the active routing set. Containers do not represent separate physical machines.

The browser never contacts shards. It loads the coordinator page, sends `/draw` and `/clear` HTTP requests, and receives `/ws` events from that same service. WebSocket snapshots and updates carry per-tile sequence positions so the browser can detect a missing update and request a fresh state by reconnecting.

## Tile coordinates and deterministic routing (Stage 3A)

`shared/tiles.py` is imported by both coordinator and shards. It validates a pixel as strict integer coordinates with `0 <= x,y < 1000`. Tile column and row are `x // 25` and `y // 25`. The row-major ordinal is `tile_y * 40 + tile_x`; the stable identifier is `tile-{row:02d}-{column:02d}`, for example `tile-00-01`.

The active shard IDs are sorted lexically. The owner is `sorted_shard_ids[tile_index % shard_count]`. This uses arithmetic, not Python's randomized `hash()`, is independent of environment-list order, and distributes 1,600 tiles across three shards as 533, 533, and 534. Example: `(25,0)` is `tile-00-01`, ordinal 1, and goes to `shard-2`; `(999,999)` has ordinal 1599 and goes to `shard-1`.

Modulo routing seeds the initial owner. The coordinator's durable tile ownership table records transfers and current epochs. Changing `SHARD_IDS` still remaps initial assignments for unregistered tiles, so keep the active shard set fixed while data matters.

## Draw, read, and Clear flow

1. The coordinator validates the HTTP session cookie and draw model. The browser cannot choose an owner ID.
2. The coordinator derives the tile, reads its current owner and epoch from SQLite, then sends `POST /pixels` only to that shard.
3. The shard recalculates the tile from `x,y`, checks the submitted tile ID and epoch, and rejects writes to a fenced or stale owner.
4. The shard commits the pixel, operation ID, and tile sequence in one SQLite transaction. A retry with the same operation ID returns the stored result. Only after a valid receipt does the coordinator update its cache, broadcast `draw`, and return success.
5. `GET /state` and a new WebSocket snapshot gather pixel rows and active tile cursors from all shards. A shard read failure returns an error instead of silently presenting an incomplete canvas. The WebSocket snapshot is sent while `canvas_lock` also prevents mutations and socket registration races.
6. Clear records a durable coordinator intent with a stable operation ID, then asks every active shard to prepare an owner-scoped coordinate list. The coordinator asks all shards to commit pixel deletion; each commit is idempotent and deletes only rows still owned by that user. After every shard commits, the coordinator moves to `finalizing`. Each shard then appends one Clear event per affected tile to `pixel_operations`, at that tile's next sequence, and marks its participant history finalized. Only after every shard finalizes does the coordinator mark the Clear complete, refresh state, and broadcast. Recovery repeats both phases safely.

Sessions persist in the coordinator's SQLite volume. The session cookie is HTTP-only and SameSite=Lax; `SESSION_COOKIE_SECURE=true` adds the Secure flag for HTTPS deployments, and the public Compose override enables it. Active WebSocket connections remain in memory. Each pixel row has one current color and owner; an overwrite replaces both values. The coordinator's pixel dictionary is a cache refreshed from shard databases on reads.

## Ordering and failure boundary

The coordinator holds one `asyncio.Lock` across draw shard I/O, cache mutation, broadcasts, state snapshots, and WebSocket registration. A draw is not acknowledged or broadcast until its owner shard returns a valid commit receipt. Draw events include the tile ID, ownership epoch, and durable tile sequence. Clear events include the sequence position for each changed tile. The browser keeps a cursor per tile: already-seen sequences are ignored; the next sequence is applied; a gap or backwards epoch disables drawing and reconnects for a new snapshot. The snapshot contains authoritative pixels and the corresponding durable tile positions. A failed broadcast send closes that socket so the browser resynchronizes. Transfer activation and coordinator ownership cutover are also serialized with snapshots. Multi-coordinator ordering is not implemented. Different tiles are independent, so clients detect gaps within each tile without imposing a global total order.

Clear spans multiple independent shard transactions. Its prepare intent, participant progress, and coordinate set are durable on the coordinator and shards; startup recovery retries unfinished work. Pixel deletion happens before history finalization, but replayable Clear events are not appended until all participants have committed. If history finalization itself is interrupted, the coordinator remains in a pending phase; migration/replay is blocked until recovery finishes. New draws and transfers are blocked while an intent remains unfinished. An outage can temporarily leave participants at different commit phases and the request returns an error; recovery completes later. This is not atomic across shard databases. A Clear is represented by a per-tile event with the same operation ID and initiating user, ordered at the tile's next sequence. Its WebSocket message carries those tile sequence positions. A no-op Clear remains in coordinator history but has no tile events. The legacy shard `DELETE /pixels?user_id=...` endpoint is a direct one-shard delete and bypasses this protocol; the coordinator does not use it.

## Browser resynchronization

`GET /state` returns `{pixels, positions}`. A WebSocket starts with `{type: "state", pixels, positions, undo_available}`; the last field is scoped to the connected session. Each shard's `/tiles/positions` endpoint reads durable tile epochs and last sequences, including a fenced source until coordinator ownership changes; the coordinator filters by its ownership registry. Untouched tiles need no entry because their initial cursor is epoch 1, sequence 0. The coordinator reads pixel rows and positions while holding `canvas_lock`, registers the socket, and sends the state before allowing subsequent mutations. Updates after that boundary arrive as ordered WebSocket events.

The page applies an event only when its sequence is the next one for that tile. It ignores repeats, and closes/reconnects when a sequence is missing or an epoch moves backwards. A reconnect paints a full snapshot, including Clear effects, then installs its cursors and reenables drawing. Missing shard data causes snapshot failure and retry; a partial canvas is not accepted. The protocol assumes one coordinator process. It does not maintain a browser event log or define an order between separate tiles.

## Snapshot restoration, hashes, and Undo

An active shard persists immutable tile checkpoints containing pixels, epoch, and last sequence. Restore resets that tile to the saved baseline and replays every later contiguous draw, Clear, and Undo event in one local SQLite transaction. A log gap aborts restore; it does not silently return partial state. The coordinator also persists a completed whole-canvas checkpoint manifest and pixels in its SQLite database, after saving and verifying a snapshot on each active tile owner under the single-coordinator write lock. Checkpoint restore first validates both the global journal and every per-tile suffix, persists a recovery plan, then holds a durable read/write barrier until all tile restores and the final expected hash succeed. The manifest requires the coordinator volume; replay requires the current owners' durable operation logs. The protocol assumes coordinator-mediated writes and one coordinator process; direct shard writes and multiple coordinators are outside its consistency guarantee.

The coordinator's `GET /hash` computes SHA-256 from the merged current pixel colors using a versioned deterministic serialization: fixed header, then occupied pixels sorted by row-major tile index and local y/x, uppercase `#RRGGBB` records. It excludes owners. Equal visible canvas states therefore hash equally across shard placement. This verifies final state against an expected reference hash.

The coordinator stores a durable per-session stack of up to ten undoable logical actions. A new draw or effective Clear appends one entry; if the stack is full, it evicts the oldest still-undoable entry without deleting the operation log. Consumed and evicted entries never become undoable again after later draws. `GET /undo/state` and the initial WebSocket snapshot expose the authoritative available count (0–10); count updates are sent to every tab for that session. Empty history returns `nothing_to_undo`, and repeated `X-Operation-ID` requests return the same saved result.

Draw Undo is one ordered operation at its current owning shard. The shard checks the current owner and expected color before restoring the saved prior pixel. A newer write by another session is recorded as a skipped Undo and remains visible. Clear is one logical stack entry with its pre-Clear pixel values durably saved by the coordinator before shard commit. Clear Undo is a recoverable compensation: each current tile owner restores only coordinates with no later operation in that tile log and no current pixel. A later write, including one subsequently cleared, prevents restoration. Each tile appends an idempotent `undo_clear` event so snapshots, migration, and replay preserve the compensation. If a shard fails partway through, the entry stays undoable and the same request ID can retry; draws, Clear, and migration wait until that pending Undo is resolved. This multi-shard compensation is recoverable, not atomic. Undo history is per session; separate sessions cannot consume each other's entries.

The coordinator journal assigns one commit position to each completed Draw, Clear, or Undo after the shard receipts are validated. Pending intents block later global commits and are retried after restart, preserving a contiguous coordinator order across operations that touch unrelated tiles. Each event retains the independent local tile sequence positions it advanced. `GET /admin/history` exposes the events; `POST /admin/history/verify` reconstructs a whole-canvas state from a coordinated checkpoint through a requested global position and can compare it with a reference hash. `GET /admin/checkpoints/{checkpoint_id}/frame?through_position=N` returns the corresponding colors and hash for the local timelapse player at `/admin/timelapse`. Frames are available only from the selected completed checkpoint through a contiguous committed suffix. The ordering guarantee requires all writes to pass through the single coordinator.

## Shard APIs and storage

Each shard runs `shard.main:create_app()` with `SHARD_ID`, `SHARD_IDS`, `PORT`, and `SHARD_DB_PATH`:

- `GET /health`: checks the shard SQLite connection and returns identity, status, and version.
- `GET /info`: reports its ID, port, database path, and service metadata.
- `POST /records`, `GET /records`, `GET /records/{record_key}`: infrastructure persistence checks.
- `POST /pixels`, `GET /pixels`, `DELETE /pixels?user_id=...`: the tile-owned pixel store.
- `POST /clear/{operation_id}/prepare`, `/commit`, and `/finalize`: durable participant side of coordinator Clear recovery and per-tile history finalization.
- `GET /tiles/positions` returns durable tile epochs and last sequences for browser snapshots.
- `POST /tiles/{tile_id}/snapshots` persists a checkpoint; `POST /tiles/{tile_id}/snapshots/{snapshot_id}/restore` restores it and replays later operations.
- `GET /tiles/{tile_id}/snapshots/{snapshot_id}` reads one immutable snapshot; `POST /tiles/{tile_id}/snapshots/coordinated` installs a coordinator-verified baseline and replays its contiguous local suffix.
- Tile snapshot, paged operation-log, install, import, fence, and activate routes support migration and recovery.

The coordinator's `GET /admin/shards` requires `X-Admin-Token` because its response includes shard URLs and membership. It probes configured and registered `/health` URLs concurrently with bounded timeouts and labels configured members, runtime-registered members, and health-only URLs separately. Docker health checks use the unauthenticated coordinator `GET /health` endpoint and do not depend on this admin route. `POST /admin/shards/register` uses the same token, checks both `/health` and `/info` identity responses, and stores the new member's ID and base URL in coordinator SQLite. Registered members become eligible destinations and are included in state reads and cross-shard Clear participants. `SHARD_IDS` remains the fixed modulo placement set; registration changes no tile owner. The current owner is read from the coordinator's durable per-tile ownership registry.

Coordinator browser-facing routes include `POST /undo` for bounded, owner-checked user undo, `GET /undo/state` for session-scoped availability, and `GET /hash` for the merged visible canvas hash.

The admin-protected `POST /admin/hash/verify` accepts `{"expected_hash":"<64 hexadecimal characters>"}` with `X-Admin-Token` and returns the computed canonical hash and a match boolean. It reads every shard and fails with `503` if any shard is unavailable; it never verifies a partial canvas. This compares the current reconstructed canvas to a supplied reference and does not independently prove historical timelapse correctness.

`POST /admin/checkpoints` creates a coordinated baseline; `GET /admin/checkpoints` lists checkpoint status and `GET /admin/checkpoints/{checkpoint_id}` returns its manifest. `GET /admin/history?after_position=N&limit=100` pages the committed global event journal and reports whether a pending operation makes history incomplete. `POST /admin/history/verify` accepts a `checkpoint_id`, optional `through_position`, and optional reference `expected_hash`, then replays global commits and reports replayed/current/reference hash comparisons. `POST /admin/checkpoints/restore` accepts the checkpoint ID, its expected current replay hash, and a stable recovery ID. `GET /admin/checkpoint-recoveries/{recovery_id}` reports recovery progress after an interrupted request. These admin routes require `X-Admin-Token`.

`POST /admin/replay/verify` is a read-only admin facility for comparing replayed per-tile cuts to a supplied canonical hash. Its request is `{"expected_hash":"<64 hexadecimal characters>"}` or `{"expected_hash":"...","checkpoint":{"tile-00-00":{"epoch":2,"sequence":14},"tile-00-01":{"epoch":1,"sequence":8}}}`. An explicit checkpoint must name every currently initialized tile. Without one, the coordinator captures each initialized tile's current owner, epoch, and high-water sequence. It reads durable snapshot baselines through `GET /tiles/{tile_id}/snapshots`, chooses the latest baseline no later than the requested sequence and epoch, and replays the contiguous suffix using the existing Draw, Clear, Undo, and Clear-Undo event semantics. If no baseline applies, it starts at the empty sequence-zero state and requires history from sequence one; any missing sequence, invalid event, or unavailable shard causes rejection (`409` for unusable history, `503` for unavailable storage), never a partial hash. The response reports both hashes, `matches`, visible pixel count, and per-tile owner/epoch/sequence context when they differ. Replay does not alter live pixels, ownership, epochs, sequence positions, snapshots, or operation rows.

The `/admin/replay/verify` cut remains a vector of independent per-tile prefixes and must not be interpreted as a historical global frame. For chronological checks, the separate coordinator journal replay starts from a coordinated checkpoint and applies logical deltas in contiguous global commit-position order. It checks before-state equality, event uniqueness, local per-tile sequence continuity, and the final canonical hash. The non-Docker Python suite passes; separate isolated runs also passed all four real-container integration tests and all ten browser tests.

`shard1_data`, `shard2_data`, and `shard3_data` are separate named Docker volumes, each mounted at `/data` and containing `/data/shard.sqlite3`. Normal stop/restart/recreation preserves the named volumes. In this audit, the normal Compose project showed a healthy coordinator and three healthy shards; inspection confirmed three distinct shard volume mounts and the private project bridge network. A separate disposable Compose project passed all four real-container integration tests and all ten browser tests, including restart/recovery, scaled pointer input, responsive layout, admin authentication, and timelapse playback. Its generated containers, volumes, and network were cleaned up without touching the normal project. The optional fourth-shard Compose file parsed, but a live shard-4 registration/migration was not performed in this audit.

## Implemented and future boundaries

Implemented behavior includes deterministic initial tile mapping, durable ownership and sessions, per-shard SQLite pixels and per-tile draw/Clear logs, operation deduplication, per-tile WebSocket gap detection and snapshot resynchronization, live copying with a short fenced cutover, automatic recovery of pending transfers and Clears, and snapshot-plus-log replay for migration. In this audit, the default non-Docker Python suite passed 99 tests and skipped 11 opt-in integration/browser tests; the isolated Docker integration and browser suites passed separately.

Not implemented: automatic tile balancing, shard removal, atomic cross-shard Clear/Undo, zero-pause cutover, multiple coordinators, and cross-process WebSocket fan-out. Runtime registration enrolls a reachable shard for explicit per-tile transfers; it does not change initial modulo placement or move tiles automatically. Reconnect restores current state rather than replaying missed messages. Tile restore and migration replay support draw, Clear, and Undo history; the final visible state can be compared with the deterministic `/hash` output. Public hosting and the optional fourth-shard Compose workflow have not been deployed or verified.
