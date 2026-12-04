# Project handoff report

Updated 16 November 2026. Current working branch: `tanisha/live-migration`.

> **Historical report:** The observations below describe the `tanisha/live-migration` checkout as of 16 November 2026. Its historical test counts, branch/commit statements, and then-current limits do not describe the present `integration/distributed-prototype` working tree. Since then, the project added durable per-tile Clear history, browser update positions, a global commit journal, coordinated checkpoint replay, a local timelapse player, and a local fault/recovery dashboard. The latest non-Docker Python run passed 98 tests, skipped 1, and deselected 6 integration/browser tests; focused recovery/migration/history/checkpoint tests passed 75. Previous runtime verification reported three isolated recovery tests and six browser tests passing, coordinated checkpoint/restore, and shard-4 migration/restart persistence. In this audit the coordinator API reported all four shards healthy, but Docker Desktop denied CLI access, so container mounts and networks could not be independently inspected. The Caddy public-proxy configuration has not been deployed or tested against a public hostname. See README.md and ARCHITECTURE.md for current implementation boundaries.

## What the app does now

The browser sends a pixel draw to the coordinator. The coordinator finds which 25×25 tile contains that pixel and sends the draw to the tile's current shard. That shard saves the pixel and its place in the draw history in SQLite. The coordinator then tells connected browsers to paint the change. There are three shard containers, each with its own database volume. The coordinator also keeps session identities and tile ownership in its own SQLite volume.

## Work completed since the earlier progress review

1. **Made the canvas behave properly.** Two neighbouring colours used to cover each other on screen. We changed drawing to show one stored pixel as one canvas pixel and added zoom that keeps clicks aligned. If the connection drops, the page now reconnects and reloads the canvas before accepting another draw. The “Clear my pixels” button now reports when only some shards could be cleared and refreshes the page's view of the saved data.

   **Distributed concepts:** client synchronization (getting the browser back in line with saved state) and partial failure (one shard can fail while others succeed).

2. **Made ownership survive a restart.** The app used to forget which pixels belonged to a browser when the main server restarted. It now saves the browser's session and tile ownership in SQLite. Existing session databases are upgraded without deleting their users.

   **Distributed concepts:** durable state (important facts survive a process restart) and an ownership registry (the saved record of which shard owns each tile).

3. **Made draw retries safe.** The coordinator gives every draw an ID, and a caller can reuse that ID when retrying a request whose reply was lost. The shard saves the ID with the pixel and returns the first result for a matching retry. It also numbers draws within each tile, so the transfer process knows their order.

   **Distributed concepts:** idempotency (repeating one request does not apply it twice), per-tile ordering, and epochs (version numbers that reject writes sent to an old tile owner).

4. **Made interrupted transfers resume.** If a server stopped halfway through moving a tile, the coordinator used to need another manual request. It now saves the transfer step and retries automatically when the coordinator or shard comes back.

   **Distributed concepts:** a durable state machine (saved transfer steps) and crash recovery through safe retries.

5. **Kept drawing available during most of a transfer.** The old approach stopped drawing before copying a tile. Now the old shard keeps taking draws while the new shard receives the saved pixels and draw history. The coordinator copies any newer draws, pauses that tile briefly, blocks the old shard from writing, then switches ownership. Other tiles keep working throughout.

   **Distributed concepts:** live migration, snapshot plus log catch-up (copying changes made after the snapshot), and fencing (stopping the old owner before the new one takes over).

6. **Put testing on one command.** `./scripts/test-all.sh` runs the code tests, real Docker tests, and browser tests using a separate temporary canvas. GitHub Actions runs that same command after a push. The failure tests deliberately stop source and destination shards, restart the coordinator, and lose replies at several transfer steps. They check that saved draws arrive at the new owner and the old owner cannot accept new writes after the switch.

   **Distributed concepts:** fault injection (deliberately causing outages) and end-to-end checks across the coordinator, shards, storage, and browser.

## Verified state

- Latest implementation commit before this report: `5079f4b` on `tanisha/live-migration`.
- Local full pipeline: **50 unit tests passed, 3 Docker integration tests passed, 3 Chromium browser tests passed**. Four opt-in tests appear as skipped during the first unit-only command; the script runs them in the later stages.
- [GitHub Actions run for live migration](https://github.com/Vidur-Shah04/Collaborative-Pixel-Canvas/actions/runs/43924890406): passed.
- The branch is pushed. No pull request has been opened or merged; `main` is not the current implementation branch.

## How to run and verify

From the `source` checkout, with Docker running:

```sh
test -f .env || cp .env.example .env
docker compose up --build
```

Open <http://localhost:8000/>. In the same folder, `docker compose down` stops the normal app and keeps its data. Do not use `down -v` for data you want to keep.

To run every check, free port 8000 first by stopping the normal app, then run:

```sh
./scripts/test-all.sh
```

This needs Python 3.12 and Docker. The first run downloads dependencies and Chromium. The script uses its own temporary Compose project and deletes only that project's test volumes.

## Follow-up items (historical report; rechecked 1 December 2026)

1. When Docker CLI access is restored, independently inspect the normal stack's volume/network attachments and repeat the fourth-shard registration and transfer checks. Previous runtime verification reported shard-4 registration, epoch-2 migration, stale-owner rejection, 24 operations during migration, and persistence after restart.
2. Keep `SHARD_IDS` fixed while existing data matters; registration adds an explicit transfer destination but does not rebalance initial modulo ownership.
3. The coordinator now has a durable commit journal for Draw, Clear, and Undo, coordinated checkpoint manifests, global replay/hash verification, and a durable restore barrier. The local global-history player and fault/recovery dashboard are implemented. This audit's Python and focused test counts are above; local HTTP health/state/hash and dashboard routes responded, and the shard overview reported all four shards healthy. Docker's daemon is inaccessible to this session, so container-level health and volume/network attachments were not independently checked.
4. A Caddy public-proxy configuration is prepared with `/admin` blocked and the coordinator port unpublished. It has not been deployed or tested against a public hostname; public hosting remains unverified.
5. Run opt-in browser and Docker integration suites again when Docker CLI access is available; the ordinary Python suite passes using a workspace temporary-directory workaround.

Current code also retains the documented limits: cutover briefly pauses writes to the migrating tile; multiple coordinator replicas and cross-process WebSocket fan-out are unsupported; and Clear/Undo recovery across multiple shards is recoverable but not atomic.
