"""Browser-facing coordinator for the collaborative pixel canvas."""

from pathlib import Path
from contextlib import asynccontextmanager, suppress
import asyncio
import logging
import os
import re
import secrets
import uuid
import sqlite3
import time
import json
import hashlib
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from shared.tiles import TILE_COLUMNS, TILE_ROWS, TileAddress, configured_shard_ids, shard_for_tile, tile_for_pixel

logger = logging.getLogger(__name__)


class ConnectionManager:
    def __init__(self) -> None:
        self.active_connections: list[WebSocket] = []
        self.connection_users: dict[WebSocket, str] = {}

    def connect(self, websocket: WebSocket, user_id: str) -> None:
        self.active_connections.append(websocket)
        self.connection_users[websocket] = user_id

    def disconnect(self, websocket: WebSocket) -> None:
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
        self.connection_users.pop(websocket, None)

    async def broadcast(self, message: dict) -> None:
        for connection in self.active_connections.copy():
            try:
                await asyncio.wait_for(connection.send_json(message), timeout=2.0)
            except Exception:
                logger.exception("WebSocket broadcast failed; dropping connection")
                self.disconnect(connection)
                try:
                    await asyncio.wait_for(connection.close(code=1012, reason="Update delivery failed; resync required"), timeout=1.0)
                except Exception:
                    logger.debug("WebSocket was already closed after failed delivery")

    async def broadcast_user_state(self, user_id: str, available: int) -> None:
        for connection in self.active_connections.copy():
            if self.connection_users.get(connection) != user_id:
                continue
            try:
                await asyncio.wait_for(connection.send_json(
                    {"type": "undo_state", "available": available, "limit": 10}), timeout=2.0)
            except Exception:
                self.disconnect(connection)

    async def broadcast_canvas_state(self, state: dict) -> None:
        for connection in self.active_connections.copy():
            user_id = self.connection_users.get(connection)
            if user_id is None:
                continue
            try:
                message = {"type": "state", "pixels": state["pixels"],
                           "positions": state["positions"],
                           "undo_available": undo_history_count(user_id)}
                await asyncio.wait_for(connection.send_json(message), timeout=2.0)
            except Exception:
                self.disconnect(connection)

    async def resync_all(self) -> None:
        """Force browsers to fetch an authoritative snapshot after an unknown commit."""
        for connection in self.active_connections.copy():
            self.disconnect(connection)
            try:
                await asyncio.wait_for(connection.close(code=1012, reason="Canvas resynchronizing"), timeout=2.0)
            except Exception:
                logger.exception("WebSocket resynchronization close failed")


manager = ConnectionManager()


@asynccontextmanager
async def lifespan(_: FastAPI):
    recovery_task = asyncio.create_task(recover_pending_work())
    try:
        yield
    finally:
        recovery_task.cancel()
        with suppress(asyncio.CancelledError):
            await recovery_task


app = FastAPI(title="Collaborative Pixel Canvas", lifespan=lifespan)
# Serializes state changes and their broadcasts with WebSocket state snapshots.
canvas_lock = asyncio.Lock()
tile_transfer_locks: dict[str, asyncio.Lock] = {}

# Session tokens are issued by the server and never accepted from request bodies.
# The dictionary is a process-local cache; the durable mapping is in SQLite.
sessions: dict[str, str] = {}
# Coordinate -> {color, owner} cache, refreshed from the shard stores on reads.
pixels: dict[str, dict[str, str]] = {}
SESSION_COOKIE = "canvas_session"
SESSION_COOKIE_SECURE = os.getenv("SESSION_COOKIE_SECURE", "false").strip().lower() == "true"
SESSION_TTL_SECONDS = 30 * 24 * 60 * 60
DEFAULT_SHARD_URLS = (
    "shard-1=http://shard-1:8001,"
    "shard-2=http://shard-2:8002,"
    "shard-3=http://shard-3:8003"
)
SHARD_HEALTH_TIMEOUT = httpx.Timeout(connect=1.0, read=2.0, write=1.0, pool=1.0)
SHARD_OPERATION_TIMEOUT = httpx.Timeout(connect=1.0, read=5.0, write=5.0, pool=1.0)
OWNERSHIP_DB_PATH = Path(os.getenv("OWNERSHIP_DB_PATH", str(Path(__file__).parent / "data" / "ownership.sqlite3")))


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        SESSION_COOKIE, token, httponly=True, samesite="lax",
        max_age=SESSION_TTL_SECONDS, secure=SESSION_COOKIE_SECURE,
    )


def ownership_for_tile(tile: TileAddress) -> tuple[str, int]:
    """Read the durable, fixed-set ownership record for one tile."""
    OWNERSHIP_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(OWNERSHIP_DB_PATH, timeout=5.0) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS tile_owners (tile_id TEXT PRIMARY KEY, shard_id TEXT NOT NULL, epoch INTEGER NOT NULL)")
        connection.execute("INSERT OR IGNORE INTO tile_owners VALUES (?, ?, 1)",
                           (tile.tile_id, shard_for_tile(tile)))
        row = connection.execute("SELECT shard_id, epoch FROM tile_owners WHERE tile_id = ?", (tile.tile_id,)).fetchone()
    return row[0], row[1]


def ownership_for_tile_readonly(tile: TileAddress) -> tuple[str, int]:
    """Read registered ownership without seeding or changing the ownership DB."""
    if not OWNERSHIP_DB_PATH.exists():
        return shard_for_tile(tile), 1
    uri = f"file:{OWNERSHIP_DB_PATH.as_posix()}?mode=ro"
    try:
        with sqlite3.connect(uri, uri=True, timeout=5.0) as connection:
            row = connection.execute(
                "SELECT shard_id, epoch FROM tile_owners WHERE tile_id = ?", (tile.tile_id,)
            ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return shard_for_tile(tile), 1
        raise
    return (row[0], row[1]) if row else (shard_for_tile(tile), 1)


def ownership_db() -> sqlite3.Connection:
    OWNERSHIP_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(OWNERSHIP_DB_PATH, timeout=5.0)
    connection.row_factory = sqlite3.Row
    connection.execute("""CREATE TABLE IF NOT EXISTS transfers (
        tile_id TEXT PRIMARY KEY, source TEXT NOT NULL, destination TEXT NOT NULL,
        old_epoch INTEGER NOT NULL, phase TEXT NOT NULL)""")
    connection.execute("""CREATE TABLE IF NOT EXISTS shard_members (
        shard_id TEXT PRIMARY KEY, base_url TEXT NOT NULL)""")
    connection.execute("""CREATE TABLE IF NOT EXISTS clear_operations (
        operation_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, participants TEXT NOT NULL,
        phase TEXT NOT NULL, coordinates TEXT NOT NULL DEFAULT '[]',
        history_finalized INTEGER NOT NULL DEFAULT 0, previous_pixels TEXT NOT NULL DEFAULT '[]',
        positions TEXT NOT NULL DEFAULT '[]', action_order INTEGER,
        clear_all INTEGER NOT NULL DEFAULT 0)""")
    clear_columns = {row[1] for row in connection.execute("PRAGMA table_info(clear_operations)")}
    for name, declaration in (
        ("previous_pixels", "TEXT NOT NULL DEFAULT '[]'"),
        ("positions", "TEXT NOT NULL DEFAULT '[]'"),
        ("action_order", "INTEGER"),
        ("clear_all", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in clear_columns:
            connection.execute(f"ALTER TABLE clear_operations ADD COLUMN {name} {declaration}")
    connection.execute("""CREATE TABLE IF NOT EXISTS user_action_counters (
        user_id TEXT PRIMARY KEY, next_action INTEGER NOT NULL)""")
    connection.execute("""CREATE TABLE IF NOT EXISTS user_draw_actions (
        operation_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, action_order INTEGER NOT NULL,
        shard_id TEXT NOT NULL, tile_id TEXT NOT NULL, x INTEGER NOT NULL, y INTEGER NOT NULL,
        color TEXT NOT NULL, previous_pixel TEXT, epoch INTEGER NOT NULL,
        sequence INTEGER, status TEXT NOT NULL, undone INTEGER NOT NULL DEFAULT 0,
        UNIQUE(user_id, action_order))""")
    connection.execute("""CREATE TABLE IF NOT EXISTS user_undo_history (
        action_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, action_order INTEGER NOT NULL,
        action_type TEXT NOT NULL, payload TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'undoable', UNIQUE(user_id, action_order))""")
    connection.execute("CREATE TABLE IF NOT EXISTS coordinator_schema (version TEXT PRIMARY KEY)")
    connection.execute("""CREATE TABLE IF NOT EXISTS global_history_state (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1), next_position INTEGER NOT NULL)""")
    connection.execute("INSERT OR IGNORE INTO global_history_state(singleton,next_position) VALUES(1,1)")
    connection.execute("""CREATE TABLE IF NOT EXISTS global_operations (
        operation_id TEXT PRIMARY KEY, operation_type TEXT NOT NULL, user_id TEXT NOT NULL,
        status TEXT NOT NULL, commit_position INTEGER UNIQUE, intent_json TEXT NOT NULL,
        event_json TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        committed_at TEXT)""")
    connection.execute("""CREATE TABLE IF NOT EXISTS coordinated_checkpoints (
        checkpoint_id TEXT PRIMARY KEY, status TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at TEXT,
        commit_position INTEGER, manifest_json TEXT, canvas_hash TEXT, error TEXT)""")
    connection.execute("""CREATE TABLE IF NOT EXISTS checkpoint_recoveries (
        recovery_id TEXT PRIMARY KEY, checkpoint_id TEXT NOT NULL,
        status TEXT NOT NULL, plan_json TEXT NOT NULL, expected_hash TEXT NOT NULL,
        error TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        completed_at TEXT)""")
    if not connection.execute(
        "SELECT 1 FROM coordinator_schema WHERE version='rolling-undo-v1'"
    ).fetchone():
        legacy_draws = connection.execute(
            "SELECT * FROM user_draw_actions WHERE status='committed' ORDER BY user_id,action_order"
        ).fetchall()
        for action in legacy_draws:
            state = "consumed" if action["undone"] else "undoable"
            payload = {
                "operation_id": action["operation_id"], "tile_id": action["tile_id"],
                "x": action["x"], "y": action["y"], "color": action["color"],
                "previous_pixel": json.loads(action["previous_pixel"]) if action["previous_pixel"] else None,
            }
            connection.execute(
                "INSERT OR IGNORE INTO user_undo_history(action_id,user_id,action_order,action_type,payload,status) "
                "VALUES(?,?,?,?,?,?)",
                (action["operation_id"], action["user_id"], action["action_order"], "draw",
                 json.dumps(payload), state),
            )
        connection.execute(
            "UPDATE user_undo_history SET status='evicted' WHERE status='undoable' "
            "AND action_id IN (SELECT action_id FROM (SELECT action_id,ROW_NUMBER() OVER "
            "(PARTITION BY user_id ORDER BY action_order DESC) AS rank FROM user_undo_history "
            "WHERE status='undoable') WHERE rank>10)"
        )
        connection.execute("INSERT INTO coordinator_schema(version) VALUES('rolling-undo-v1')")
    connection.execute("""CREATE TABLE IF NOT EXISTS undo_attempts (
        attempt_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, status TEXT NOT NULL,
        target_operation_id TEXT, response TEXT, action_type TEXT, action_payload TEXT)""")
    undo_columns = {row[1] for row in connection.execute("PRAGMA table_info(undo_attempts)")}
    for name in ("action_type", "action_payload"):
        if name not in undo_columns:
            connection.execute(f"ALTER TABLE undo_attempts ADD COLUMN {name} TEXT")
    clear_columns = {row[1] for row in connection.execute("PRAGMA table_info(clear_operations)")}
    if "history_finalized" not in clear_columns:
        connection.execute("ALTER TABLE clear_operations ADD COLUMN history_finalized INTEGER NOT NULL DEFAULT 0")
        # Earlier completed Clears were not ordered with tile operations and
        # cannot be backfilled into replay history without inventing an order.
        connection.execute("UPDATE clear_operations SET history_finalized=1 WHERE phase='committed'")
    if "clear_all" not in clear_columns:
        connection.execute("ALTER TABLE clear_operations ADD COLUMN clear_all INTEGER NOT NULL DEFAULT 0")
    # Schema creation and compatibility migrations above use DML. Commit that
    # initialization before callers start their own explicit transactions.
    connection.commit()
    return connection


def begin_global_operation(operation_id: str, operation_type: str, user_id: str,
                           intent: dict) -> sqlite3.Row:
    """Durably reserve one logical operation before sending it to a shard."""
    encoded = json.dumps(intent, sort_keys=True, separators=(",", ":"))
    with ownership_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute(
            "SELECT 1 FROM checkpoint_recoveries WHERE status='restoring' LIMIT 1"
        ).fetchone():
            raise HTTPException(status_code=503, detail="checkpoint recovery barrier is active")
        row = connection.execute(
            "SELECT * FROM global_operations WHERE operation_id=?", (operation_id,)
        ).fetchone()
        if row is not None:
            if ((row["operation_type"], row["user_id"], row["intent_json"])
                    != (operation_type, user_id, encoded)):
                raise HTTPException(status_code=409, detail="global operation ID reused with different action")
            return row
        pending = connection.execute(
            "SELECT operation_id FROM global_operations WHERE status='pending' LIMIT 1"
        ).fetchone()
        if pending is not None:
            raise HTTPException(status_code=503, detail="global operation recovery pending; retry its operation ID")
        connection.execute(
            "INSERT INTO global_operations(operation_id,operation_type,user_id,status,intent_json) "
            "VALUES(?,?,?,'pending',?)", (operation_id, operation_type, user_id, encoded),
        )
        return connection.execute(
            "SELECT * FROM global_operations WHERE operation_id=?", (operation_id,)
        ).fetchone()


def commit_global_operation(operation_id: str, event: dict) -> dict:
    """Assign the next global commit position once the shard receipt is durable."""
    encoded = json.dumps(event, sort_keys=True, separators=(",", ":"))
    with ownership_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT status,commit_position,event_json FROM global_operations WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        if row is None:
            raise RuntimeError("global operation intent is missing")
        if row["status"] == "committed":
            stored = json.loads(row["event_json"])
            if {key: value for key, value in stored.items() if key != "commit_position"} != event:
                raise HTTPException(status_code=409, detail="committed global operation payload conflict")
            return stored
        counter = connection.execute(
            "SELECT next_position FROM global_history_state WHERE singleton=1"
        ).fetchone()[0]
        event_with_position = {**event, "commit_position": counter}
        encoded = json.dumps(event_with_position, sort_keys=True, separators=(",", ":"))
        connection.execute(
            "UPDATE global_operations SET status='committed',commit_position=?,event_json=?,committed_at=CURRENT_TIMESTAMP "
            "WHERE operation_id=? AND status='pending'", (counter, encoded, operation_id),
        )
        connection.execute(
            "UPDATE global_history_state SET next_position=? WHERE singleton=1", (counter + 1,)
        )
    return event_with_position


def latest_global_position() -> int:
    with ownership_db() as connection:
        return connection.execute(
            "SELECT next_position-1 FROM global_history_state WHERE singleton=1"
        ).fetchone()[0]


def assert_global_lane_open(operation_id: str) -> None:
    with ownership_db() as connection:
        if connection.execute(
            "SELECT 1 FROM checkpoint_recoveries WHERE status='restoring' LIMIT 1"
        ).fetchone():
            raise HTTPException(status_code=503, detail="checkpoint recovery barrier is active")
        pending = connection.execute(
            "SELECT operation_id FROM global_operations WHERE status='pending' LIMIT 1"
        ).fetchone()
    if pending is not None and pending["operation_id"] != operation_id:
        raise HTTPException(status_code=503, detail="global operation recovery pending; retry its operation ID")


def commit_clear_global_event(operation_id: str, result: dict) -> None:
    with ownership_db() as connection:
        operation = connection.execute(
            "SELECT user_id FROM clear_operations WHERE operation_id=?", (operation_id,)
        ).fetchone()
        journal = connection.execute(
            "SELECT 1 FROM global_operations WHERE operation_id=?", (operation_id,)
        ).fetchone()
    if operation is None or journal is None:
        return
    changes = [{"x": pixel["x"], "y": pixel["y"],
                "before": {"x": pixel["x"], "y": pixel["y"],
                           "color": pixel["color"].upper(), "owner": pixel["owner"]},
                "after": None} for pixel in result["previous_pixels"]]
    tiles = sorted({tile_for_pixel(pixel["x"], pixel["y"]).tile_id
                    for pixel in result["previous_pixels"]})
    commit_global_operation(operation_id, {
        "operation_id": operation_id, "operation_type": "clear", "user_id": operation["user_id"],
        "tiles": tiles, "positions": result["positions"],
        "details": {"cleared": len(changes)}, "changes": changes,
    })


def add_undo_history(connection: sqlite3.Connection, user_id: str, action_id: str,
                     action_order: int, action_type: str, payload: dict) -> None:
    """Append one logical action and evict only the oldest eligible entry."""
    if connection.execute(
        "SELECT 1 FROM user_undo_history WHERE action_id=?", (action_id,)
    ).fetchone():
        return
    count = connection.execute(
        "SELECT COUNT(*) FROM user_undo_history WHERE user_id=? AND status='undoable'",
        (user_id,),
    ).fetchone()[0]
    if count >= 10:
        oldest = connection.execute(
            "SELECT action_id FROM user_undo_history WHERE user_id=? AND status='undoable' "
            "ORDER BY action_order LIMIT 1", (user_id,),
        ).fetchone()
        if oldest:
            connection.execute(
                "UPDATE user_undo_history SET status='evicted' WHERE action_id=?",
                (oldest["action_id"],),
            )
    connection.execute(
        "INSERT INTO user_undo_history(action_id,user_id,action_order,action_type,payload,status) "
        "VALUES(?,?,?,?,?,'undoable')",
        (action_id, user_id, action_order, action_type, json.dumps(payload)),
    )


def undo_history_count(user_id: str) -> int:
    with ownership_db() as connection:
        return connection.execute(
            "SELECT COUNT(*) FROM user_undo_history WHERE user_id=? AND status='undoable'",
            (user_id,),
        ).fetchone()[0]


async def finish_clear(operation_id: str) -> dict:
    """Resume a durable clear by preparing all shards before idempotent commits."""
    with ownership_db() as connection:
        op = connection.execute("SELECT * FROM clear_operations WHERE operation_id=?", (operation_id,)).fetchone()
    if op is None:
        raise ShardRequestError("coordinator", "clear operation not found", 404)
    participants = json.loads(op["participants"])
    prepared = await asyncio.gather(*(request_shard(s, "POST", f"/clear/{operation_id}/prepare",
        params={"user_id": op["user_id"], "clear_all": bool(op["clear_all"])}) for s in participants))
    if any(result.get("status") != "prepared" or result.get("operation_id") != operation_id
           or not isinstance(result.get("coordinates"), list) for result in prepared):
        raise ShardRequestError("coordinator", "a shard returned an invalid clear prepare receipt", 502)
    previous_pixels = []
    for result in prepared:
        if any(not isinstance(point, dict) or type(point.get("x")) is not int
               or type(point.get("y")) is not int for point in result["coordinates"]):
            raise ShardRequestError("coordinator", "a shard returned invalid clear coordinates", 502)
        for pixel in result.get("previous_pixels", []):
            if (not isinstance(pixel, dict) or type(pixel.get("x")) is not int
                    or type(pixel.get("y")) is not int
                    or (not op["clear_all"] and pixel.get("owner") != op["user_id"])
                    or not isinstance(pixel.get("owner"), str) or not pixel["owner"]
                    or not isinstance(pixel.get("color"), str)):
                raise ShardRequestError("coordinator", "a shard returned invalid clear undo state", 502)
            previous_pixels.append(pixel)
    coordinates = sorted({(p["x"], p["y"]) for result in prepared for p in result["coordinates"]})
    with ownership_db() as connection:
        connection.execute("UPDATE clear_operations SET phase='committing', coordinates=?, previous_pixels=? WHERE operation_id=?",
                           (json.dumps(coordinates), json.dumps(previous_pixels), operation_id))
    committed = await asyncio.gather(*(request_shard(s, "POST", f"/clear/{operation_id}/commit") for s in participants))
    if any(result.get("status") != "committed" or result.get("operation_id") != operation_id
           for result in committed):
        raise ShardRequestError("coordinator", "a shard returned an invalid clear commit receipt", 502)
    with ownership_db() as connection:
        connection.execute("UPDATE clear_operations SET phase='finalizing' WHERE operation_id=?", (operation_id,))
    finalized = await asyncio.gather(*(request_shard(s, "POST", f"/clear/{operation_id}/finalize")
                                       for s in participants))
    if any(result.get("status") != "finalized" or result.get("operation_id") != operation_id
           for result in finalized):
        raise ShardRequestError("coordinator", "a shard returned an invalid clear history receipt", 502)
    positions = [position for result in finalized for position in result.get("positions", [])]
    with ownership_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT user_id,action_order,clear_all FROM clear_operations WHERE operation_id=?", (operation_id,)).fetchone()
        action_order = row["action_order"]
        if previous_pixels and not row["clear_all"] and action_order is None:
            counter = connection.execute("SELECT next_action FROM user_action_counters WHERE user_id=?", (row["user_id"],)).fetchone()
            action_order = counter["next_action"] if counter else 1
            connection.execute(
                "INSERT INTO user_action_counters(user_id,next_action) VALUES(?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET next_action=excluded.next_action",
                (row["user_id"], action_order + 1),
            )
            connection.execute("UPDATE clear_operations SET action_order=? WHERE operation_id=?",
                               (action_order, operation_id))
        if previous_pixels and not row["clear_all"]:
            add_undo_history(connection, row["user_id"], f"clear:{operation_id}", action_order, "clear",
                             {"operation_id": operation_id, "pixels": previous_pixels,
                              "positions": positions})
        connection.execute("UPDATE clear_operations SET phase='committed', history_finalized=1, positions=? WHERE operation_id=?",
                           (json.dumps(positions), operation_id))
    return {"coordinates": coordinates, "participants": participants, "positions": positions,
            "previous_pixels": previous_pixels}


def pending_transfer(tile_id: str) -> sqlite3.Row | None:
    with ownership_db() as connection:
        return connection.execute("SELECT * FROM transfers WHERE tile_id = ?", (tile_id,)).fetchone()


def pending_clear_undo_uses_tile(connection: sqlite3.Connection, operation_id: str,
                                 tile_id: str) -> bool:
    """Allow an existing migration to finish when a durable Clear-Undo waits on it."""
    operation = connection.execute(
        "SELECT operation_type,intent_json FROM global_operations "
        "WHERE operation_id=? AND status='pending'", (operation_id,),
    ).fetchone()
    attempt = connection.execute(
        "SELECT status,action_type,action_payload FROM undo_attempts WHERE attempt_id=?",
        (operation_id,),
    ).fetchone()
    if (operation is None or operation["operation_type"] != "undo"
            or attempt is None or attempt["status"] != "pending"):
        return False

    action_type = attempt["action_type"]
    action_payload = attempt["action_payload"]
    if action_payload:
        payload = json.loads(action_payload)
    else:
        intent = json.loads(operation["intent_json"])
        if intent.get("action_type") != "clear":
            return False
        history = connection.execute(
            "SELECT action_type,payload FROM user_undo_history WHERE action_id=?",
            (intent.get("target_operation_id"),),
        ).fetchone()
        if history is None:
            return False
        action_type = history["action_type"]
        payload = json.loads(history["payload"])
    if action_type != "clear" or not isinstance(payload, dict):
        return False
    positions = payload.get("positions")
    return isinstance(positions, list) and any(
        isinstance(position, dict) and position.get("tile_id") == tile_id
        for position in positions
    )


def tile_from_id(tile_id: str) -> TileAddress:
    try:
        row, column = tile_id.removeprefix("tile-").split("-")
        tile = tile_for_pixel(int(column) * 25, int(row) * 25)
    except (ValueError, IndexError) as exc:
        raise ValueError(f"invalid transfer tile ID: {tile_id}") from exc
    if tile.tile_id != tile_id:
        raise ValueError(f"invalid transfer tile ID: {tile_id}")
    return tile


async def recover_pending_transfers_once() -> int:
    """Retry each durable transfer without blocking unrelated tiles."""
    with ownership_db() as connection:
        transfers = connection.execute("SELECT tile_id, destination FROM transfers ORDER BY tile_id").fetchall()
    recovered = 0
    for transfer in transfers:
        try:
            await transfer_tile(tile_from_id(transfer["tile_id"]), transfer["destination"])
            recovered += 1
        except Exception:
            logger.exception("Tile transfer recovery pending for %s", transfer["tile_id"])
    return recovered


async def recover_pending_draws_once() -> int:
    with ownership_db() as connection:
        actions = connection.execute(
            "SELECT operation_id,user_id,tile_id,x,y,color FROM user_draw_actions "
            "WHERE status='pending' OR operation_id IN "
            "(SELECT operation_id FROM global_operations WHERE status='pending' AND operation_type='draw') "
            "ORDER BY rowid"
        ).fetchall()
    recovered = 0
    for action in actions:
        try:
            async with canvas_lock:
                await ensure_global_history_baseline()
                begin_global_operation(action["operation_id"], "draw", action["user_id"], {
                    "x": action["x"], "y": action["y"], "color": action["color"],
                    "tile_id": action["tile_id"],
                })
                result = await commit_user_draw_action(action["operation_id"])
                pixels[f"{action['x']},{action['y']}"] = {
                    "color": action["color"], "owner": action["user_id"],
                }
                await manager.broadcast({"type": "draw", "x": action["x"], "y": action["y"],
                                         "color": action["color"], "tile_id": action["tile_id"],
                                         "epoch": result["epoch"], "sequence": result["sequence"]})
                await manager.broadcast_user_state(action["user_id"],
                                                   undo_history_count(action["user_id"]))
                recovered += 1
        except Exception:
            logger.exception("Draw recovery pending for %s", action["operation_id"])
    return recovered


async def recover_unmaterialized_global_clears_once() -> int:
    with ownership_db() as connection:
        pending = connection.execute(
            "SELECT operation_id,user_id,intent_json FROM global_operations "
            "WHERE operation_type='clear' AND status='pending' ORDER BY created_at"
        ).fetchall()
        created = 0
        for operation in pending:
            if connection.execute(
                "SELECT 1 FROM clear_operations WHERE operation_id=?", (operation["operation_id"],)
            ).fetchone():
                continue
            intent = json.loads(operation["intent_json"])
            participants = intent.get("participants")
            if not isinstance(participants, list) or not participants:
                participants = list(routing_shard_ids())
            clear_all = bool(intent.get("clear_all", False))
            connection.execute(
                "INSERT INTO clear_operations(operation_id,user_id,participants,phase,clear_all) "
                "VALUES(?,?,?,'preparing',?)",
                (operation["operation_id"], operation["user_id"], json.dumps(participants), int(clear_all)),
            )
            created += 1
    return created


async def recover_checkpoint_restores_once() -> int:
    with ownership_db() as connection:
        rows = connection.execute(
            "SELECT recovery_id FROM checkpoint_recoveries WHERE status='restoring' ORDER BY created_at"
        ).fetchall()
    recovered = 0
    for row in rows:
        try:
            async with canvas_lock:
                await perform_checkpoint_restore(row["recovery_id"])
                recovered += 1
        except Exception:
            logger.exception("Coordinated checkpoint recovery pending for %s", row["recovery_id"])
    return recovered


async def recover_pending_undos_once() -> int:
    with ownership_db() as connection:
        pending = connection.execute(
            "SELECT attempt_id,user_id FROM undo_attempts WHERE status='pending' ORDER BY rowid"
        ).fetchall()
        journal = connection.execute(
            "SELECT operation_id FROM global_operations WHERE status='pending' LIMIT 1"
        ).fetchone()
    recovered = 0
    for attempt in pending:
        if journal is not None and journal["operation_id"] != attempt["attempt_id"]:
            continue
        synthetic_token = secrets.token_urlsafe(32)
        with ownership_db() as connection:
            ensure_sessions_table(connection)
            active = connection.execute(
                "SELECT token FROM sessions WHERE user_id=? AND expires_at>? LIMIT 1",
                (attempt["user_id"], int(time.time())),
            ).fetchone()
            token = active["token"] if active else synthetic_token
            if active is None:
                connection.execute("INSERT INTO sessions(token,user_id,expires_at) VALUES(?,?,?)",
                                   (token, attempt["user_id"], int(time.time()) + 60))

        async def receive() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                 "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": "/undo", "raw_path": b"/undo", "query_string": b"",
                 "root_path": "", "headers": [(b"cookie", f"{SESSION_COOKIE}={token}".encode())],
                 "server": ("localhost", 80), "client": ("127.0.0.1", 0)}
        try:
            await undo_last_draw(Request(scope, receive), attempt["attempt_id"])
            recovered += 1
        except Exception:
            logger.exception("Undo recovery pending for %s", attempt["attempt_id"])
        finally:
            if active is None:
                with ownership_db() as connection:
                    connection.execute("DELETE FROM sessions WHERE token=?", (token,))
    return recovered


async def recover_pending_transfers() -> None:
    while True:
        try:
            await recover_pending_transfers_once()
        except Exception:
            logger.exception("Could not scan pending tile transfers; retrying")
        await asyncio.sleep(1)


async def recover_pending_work() -> None:
    """Retry durable clear intents and tile transfers after coordinator restart."""
    while True:
        try:
            await recover_checkpoint_restores_once()
            await recover_unmaterialized_global_clears_once()
            with ownership_db() as connection:
                clears = connection.execute(
                    "SELECT operation_id,user_id FROM clear_operations WHERE phase != 'committed' "
                    "OR history_finalized=0 OR operation_id IN "
                    "(SELECT operation_id FROM global_operations WHERE status='pending' AND operation_type='clear')"
                ).fetchall()
            for clear in clears:
                try:
                    async with canvas_lock:
                        with ownership_db() as connection:
                            row = connection.execute(
                                "SELECT phase, history_finalized FROM clear_operations WHERE operation_id=?",
                                (clear["operation_id"],),
                            ).fetchone()
                            journal_pending = connection.execute(
                                "SELECT 1 FROM global_operations WHERE operation_id=? AND status='pending'",
                                (clear["operation_id"],),
                            ).fetchone()
                        if row is None or (row["phase"] == "committed"
                                           and row["history_finalized"] and journal_pending is None):
                            continue
                        result = await finish_clear(clear["operation_id"])
                        commit_clear_global_event(clear["operation_id"], result)
                        try:
                            state = await load_canvas_snapshot()
                            pixels.clear()
                            pixels.update(state["cache"])
                            await manager.broadcast_canvas_state(state)
                            await manager.broadcast_user_state(clear["user_id"],
                                                               undo_history_count(clear["user_id"]))
                        except (ShardRequestError, ValueError):
                            # Every participant committed; discard coordinates from
                            # the cache and let the next snapshot retry the full read.
                            for x, y in result["coordinates"]:
                                pixels.pop(f"{x},{y}", None)
                            await manager.broadcast({"type": "clear", "pixels": [list(point) for point in result["coordinates"]],
                                                     "positions": result["positions"]})
                            await manager.broadcast_user_state(clear["user_id"],
                                                               undo_history_count(clear["user_id"]))
                except Exception:
                    logger.exception("Clear recovery pending for %s", clear["operation_id"])
            await recover_pending_draws_once()
            await recover_pending_undos_once()
            await recover_pending_transfers_once()
        except Exception:
            logger.exception("Could not scan pending durable work; retrying")
        await asyncio.sleep(1)


async def copy_tile_operations(source: str, destination: str, tile_id: str,
                               next_epoch: int, after: int, *, until: int | None = None,
                               max_pages: int | None = None) -> int:
    """Stream bounded log pages; return the last copied sequence."""
    pages = 0
    while until is None or after < until:
        page = await request_shard(source, "GET", f"/tiles/{tile_id}/operations",
                                   params={"after": after, "limit": 100})
        operations = [operation for operation in page["operations"]
                      if until is None or operation["sequence"] <= until]
        if not operations:
            break
        if any(operation["sequence"] != after + index + 1
               for index, operation in enumerate(operations)):
            raise ShardRequestError(source, "source operation log has a gap", 502)
        receipt = await request_shard(destination, "POST", f"/tiles/{tile_id}/import-operations",
                                      body={"epoch": next_epoch, "operations": operations})
        after = operations[-1]["sequence"]
        if receipt.get("last_sequence", 0) < after:
            raise ShardRequestError(destination, "destination did not import operations", 502)
        pages += 1
        if max_pages is not None and pages >= max_pages:
            break
    if until is not None and after < until:
        raise ShardRequestError(source, "source operation log ended before snapshot", 502)
    return after


async def transfer_tile(tile: TileAddress, destination: str) -> dict:
    """Copy while writes continue, then fence briefly and cut over."""
    async with tile_transfer_locks.setdefault(tile.tile_id, asyncio.Lock()):
        async with canvas_lock:
            with ownership_db() as connection:
                transfer = connection.execute(
                    "SELECT * FROM transfers WHERE tile_id = ?", (tile.tile_id,)
                ).fetchone()
                pending_operation = connection.execute(
                    "SELECT operation_id FROM global_operations WHERE status='pending' LIMIT 1"
                ).fetchone()
                waiting_clear_undo = (
                    transfer is not None and pending_operation is not None
                    and pending_clear_undo_uses_tile(
                        connection, pending_operation["operation_id"], tile.tile_id,
                    )
                )
                if connection.execute("SELECT 1 FROM checkpoint_recoveries WHERE status='restoring' LIMIT 1").fetchone():
                    raise HTTPException(status_code=503, detail="checkpoint recovery barrier is active")
                if pending_operation is not None and not waiting_clear_undo:
                    raise HTTPException(status_code=503, detail="global operation recovery pending")
                if connection.execute("SELECT 1 FROM clear_operations WHERE phase != 'committed' LIMIT 1").fetchone():
                    raise HTTPException(status_code=503, detail="clear recovery pending; retry later")
                pending_undo = connection.execute(
                    "SELECT attempt_id FROM undo_attempts WHERE status='pending' LIMIT 1"
                ).fetchone()
                if pending_undo is not None and not (
                    waiting_clear_undo
                    and pending_undo["attempt_id"] == pending_operation["operation_id"]
                ):
                    raise HTTPException(status_code=503, detail="undo recovery pending; retry its operation ID")
            if destination not in routing_shard_ids():
                raise HTTPException(status_code=422, detail="unknown destination shard")
            owner, epoch = ownership_for_tile(tile)
            with ownership_db() as connection:
                transfer = connection.execute(
                    "SELECT * FROM transfers WHERE tile_id = ?", (tile.tile_id,)
                ).fetchone()
                if transfer is None:
                    if destination == owner:
                        return {"tile_id": tile.tile_id, "owner": owner, "epoch": epoch}
                    connection.execute("INSERT INTO transfers VALUES (?, ?, ?, ?, 'preparing')",
                                       (tile.tile_id, owner, destination, epoch))
                    source, old_epoch, phase = owner, epoch, "preparing"
                else:
                    if transfer["destination"] != destination:
                        raise HTTPException(status_code=409, detail="different transfer pending")
                    source, old_epoch, phase = transfer["source"], transfer["old_epoch"], transfer["phase"]

        tile_path = f"/tiles/{tile.tile_id}"
        next_epoch = old_epoch + 1
        if phase == "preparing":
            snapshot = await request_shard(source, "GET", f"{tile_path}/snapshot")
            if snapshot["epoch"] != old_epoch:
                raise ShardRequestError(source, "source epoch changed during copy", 409)
            await request_shard(destination, "POST", f"{tile_path}/install",
                                body={"epoch": next_epoch, "last_sequence": snapshot["last_sequence"],
                                      "pixels": snapshot["pixels"], "operations": []})
            await copy_tile_operations(source, destination, tile.tile_id, next_epoch, 0,
                                       until=snapshot["last_sequence"])
            await copy_tile_operations(source, destination, tile.tile_id, next_epoch,
                                       snapshot["last_sequence"], max_pages=5)
            # All earlier draws finish before this phase change. New draws for
            # this tile pause, but unrelated tiles keep working.
            async with canvas_lock:
                with ownership_db() as connection:
                    connection.execute("UPDATE transfers SET phase = 'fencing' WHERE tile_id = ?",
                                       (tile.tile_id,))
            phase = "fencing"

        if phase == "fencing":
            await request_shard(source, "POST", f"{tile_path}/fence", params={"epoch": old_epoch})
            with ownership_db() as connection:
                connection.execute("UPDATE transfers SET phase = 'fenced' WHERE tile_id = ?",
                                   (tile.tile_id,))
            phase = "fenced"

        if phase == "fenced":
            source_snapshot = await request_shard(source, "GET", f"{tile_path}/snapshot")
            if source_snapshot["epoch"] != old_epoch or source_snapshot["active"]:
                raise ShardRequestError(source, "source fence is not durable", 409)
            try:
                destination_snapshot = await request_shard(destination, "GET", f"{tile_path}/snapshot")
            except ShardRequestError as exc:
                if exc.status_code != 404:
                    raise
                # A transfer created by the previous fenced protocol may not
                # have installed its destination before the coordinator died.
                await request_shard(destination, "POST", f"{tile_path}/install",
                                    body={"epoch": next_epoch,
                                          "last_sequence": source_snapshot["last_sequence"],
                                          "pixels": source_snapshot["pixels"], "operations": []})
                await copy_tile_operations(source, destination, tile.tile_id, next_epoch, 0,
                                           until=source_snapshot["last_sequence"])
                destination_snapshot = await request_shard(destination, "GET", f"{tile_path}/snapshot")
            if destination_snapshot["epoch"] != next_epoch:
                raise ShardRequestError(destination, "destination epoch mismatch", 409)
            await copy_tile_operations(source, destination, tile.tile_id, next_epoch,
                                       destination_snapshot["last_sequence"],
                                       until=source_snapshot["last_sequence"])
            with ownership_db() as connection:
                connection.execute("UPDATE transfers SET phase = 'installed' WHERE tile_id = ?",
                                   (tile.tile_id,))

        async with canvas_lock:
            await request_shard(destination, "POST", f"{tile_path}/activate", params={"epoch": next_epoch})
            with ownership_db() as connection:
                connection.execute("UPDATE tile_owners SET shard_id = ?, epoch = ? WHERE tile_id = ?",
                                   (destination, next_epoch, tile.tile_id))
                connection.execute("DELETE FROM transfers WHERE tile_id = ?", (tile.tile_id,))
        return {"tile_id": tile.tile_id, "owner": destination, "epoch": next_epoch}


class ShardRequestError(Exception):
    """An owner shard could not complete a routed coordinator request."""

    def __init__(self, shard_id: str, detail: str, status_code: int = 503):
        super().__init__(detail)
        self.shard_id = shard_id
        self.detail = detail
        self.status_code = status_code


class DrawRequest(BaseModel):
    x: int = Field(strict=True, ge=0, lt=1000)
    y: int = Field(strict=True, ge=0, lt=1000)
    color: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")
    operation_id: str | None = Field(default=None, min_length=1, max_length=100)


def session_for(token: str | None) -> tuple[str, str]:
    """Return a known session token and user ID, issuing them when necessary."""
    with ownership_db() as connection:
        ensure_sessions_table(connection)
        now = int(time.time())
        connection.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
        if token is not None:
            row = connection.execute("SELECT user_id FROM sessions WHERE token = ?", (token,)).fetchone()
            if row is not None:
                connection.execute("UPDATE sessions SET expires_at = ? WHERE token = ?",
                                   (now + SESSION_TTL_SECONDS, token))
                sessions[token] = row["user_id"]
                return token, row["user_id"]
        new_token = secrets.token_urlsafe(32)
        user_id = str(uuid.uuid4())
        connection.execute("INSERT INTO sessions VALUES (?, ?, ?)",
                           (new_token, user_id, now + SESSION_TTL_SECONDS))
    sessions[new_token] = user_id
    return new_token, user_id


def known_session(token: str | None) -> bool:
    if token is None:
        return False
    with ownership_db() as connection:
        ensure_sessions_table(connection)
        return connection.execute("SELECT 1 FROM sessions WHERE token = ? AND expires_at > ?",
                                  (token, int(time.time()))).fetchone() is not None


def ensure_sessions_table(connection: sqlite3.Connection) -> None:
    connection.execute("CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires_at INTEGER NOT NULL)")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(sessions)")}
    if "expires_at" not in columns:
        connection.execute("ALTER TABLE sessions ADD COLUMN expires_at INTEGER")
        connection.execute("UPDATE sessions SET expires_at = ? WHERE expires_at IS NULL",
                           (int(time.time()) + SESSION_TTL_SECONDS,))


def public_pixels() -> dict[str, str]:
    return {key: value["color"] for key, value in pixels.items()}


def canonical_canvas_hash(pixel_colors: dict[str, str]) -> str:
    """Hash visible colors in stable tile-row, tile-column, local-row order."""
    serialized = bytearray(b"collaborative-pixel-canvas-v1|1000|1000\n")
    ordered = []
    for coordinate, color in pixel_colors.items():
        try:
            x_text, y_text = coordinate.split(",", 1)
            x, y = int(x_text), int(y_text)
            tile = tile_for_pixel(x, y)
        except (ValueError, TypeError) as exc:
            raise ValueError("invalid canvas pixel coordinate") from exc
        if coordinate != f"{x},{y}":
            raise ValueError("canvas coordinates must use canonical decimal form")
        if (not isinstance(color, str) or len(color) != 7 or color[0] != "#"
                or any(character not in "0123456789abcdefABCDEF" for character in color[1:])):
            raise ValueError("invalid canvas pixel color")
        ordered.append((tile.tile_index, y % 25, x % 25, color.upper()))
    for tile_index, local_y, local_x, color in sorted(ordered):
        serialized.extend(f"{tile_index:04d},{local_y:02d},{local_x:02d},{color}\n".encode("ascii"))
    return hashlib.sha256(serialized).hexdigest()


def configured_shards() -> list[tuple[str, str]]:
    """Parse comma-separated shard-id=base-url entries from environment."""
    raw = os.getenv("SHARD_URLS") or DEFAULT_SHARD_URLS
    targets: list[tuple[str, str]] = []
    for entry in raw.split(","):
        shard_id, separator, url = entry.strip().partition("=")
        if not separator or not shard_id.strip() or not url.strip():
            raise ValueError("SHARD_URLS entries must use shard-id=http(s)://host:port")
        targets.append((shard_id.strip(), url.strip().rstrip("/")))
    return targets


def registered_shards() -> list[tuple[str, str]]:
    if not OWNERSHIP_DB_PATH.exists():
        return []
    uri = f"file:{OWNERSHIP_DB_PATH.as_posix()}?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=5.0)
        connection.row_factory = sqlite3.Row
        try:
            rows = connection.execute(
                "SELECT shard_id, base_url FROM shard_members ORDER BY shard_id"
            ).fetchall()
        finally:
            connection.close()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise
    return [(row["shard_id"], row["base_url"]) for row in rows]


def routing_shard_ids() -> tuple[str, ...]:
    """Configured IDs seed placement; registered members only add explicit owners."""
    return tuple(sorted(set(configured_shard_ids()) | {shard_id for shard_id, _ in registered_shards()}))


def shard_urls_by_id() -> dict[str, str]:
    urls = dict(configured_shards())
    for shard_id, base_url in registered_shards():
        if shard_id in urls and urls[shard_id].rstrip("/") != base_url:
            raise ValueError(f"registered shard {shard_id} conflicts with configured SHARD_URLS")
        urls[shard_id] = base_url
    shard_ids = set(routing_shard_ids())
    if not shard_ids.issubset(urls):
        raise ValueError("shard URLs must include every configured or registered member")
    return urls


async def request_shard(
    shard_id: str,
    method: str,
    path: str,
    *,
    params: dict | None = None,
    body: dict | None = None,
) -> dict:
    """Send one internal API request to the explicitly selected shard."""
    try:
        url = shard_urls_by_id()[shard_id]
    except (KeyError, ValueError) as exc:
        raise ShardRequestError(shard_id, "shard routing configuration is incomplete") from exc
    try:
        async with httpx.AsyncClient(timeout=SHARD_OPERATION_TIMEOUT) as client:
            response = await client.request(
                method, f"{url}{path}", params=params, json=body
            )
            response.raise_for_status()
        result = response.json()
        if not isinstance(result, dict):
            raise ValueError("shard response must be a JSON object")
        return result
    except httpx.HTTPStatusError as exc:
        logger.warning("Shard %s rejected %s %s: %s", shard_id, method, path, exc)
        raise ShardRequestError(shard_id, "owner shard rejected the request", exc.response.status_code) from exc
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Shard request failed for %s: %s %s: %s", shard_id, method, path, exc)
        raise ShardRequestError(shard_id, "owner shard is unavailable", 503) from exc


async def load_pixels_from_shards() -> dict[str, dict[str, str]]:
    """Read and combine current pixel records from every configured shard."""
    shard_ids = routing_shard_ids()
    results = await asyncio.gather(
        *(request_shard(shard_id, "GET", "/pixels") for shard_id in shard_ids)
    )
    state: dict[str, dict[str, str]] = {}
    for shard_id, result in zip(shard_ids, results):
        for pixel in result.get("pixels", []):
            tile = tile_for_pixel(pixel["x"], pixel["y"])
            if ownership_for_tile(tile)[0] == shard_id:
                state[f"{pixel['x']},{pixel['y']}"] = {
                    "color": pixel["color"], "owner": pixel["owner"],
                }
    return state


async def load_canvas_snapshot(*, read_only: bool = False, allow_recovery: bool = False) -> dict:
    """Read pixels and per-tile cursors while the coordinator lock is held."""
    with ownership_db() as connection:
        if not allow_recovery and connection.execute(
            "SELECT 1 FROM checkpoint_recoveries WHERE status='restoring' LIMIT 1"
        ).fetchone():
            raise ValueError("checkpoint recovery barrier is active")
        if not allow_recovery and connection.execute(
            "SELECT 1 FROM global_operations WHERE status='pending' LIMIT 1"
        ).fetchone():
            raise ValueError("global operation recovery is pending")
    shard_ids = routing_shard_ids()
    pixel_results, position_results = await asyncio.gather(
        asyncio.gather(*(request_shard(shard_id, "GET", "/pixels") for shard_id in shard_ids)),
        asyncio.gather(*(request_shard(shard_id, "GET", "/tiles/positions") for shard_id in shard_ids)),
    )
    state: dict[str, str] = {}
    cache: dict[str, dict[str, str]] = {}
    owner_for_tile = ownership_for_tile_readonly if read_only else ownership_for_tile
    for shard_id, result in zip(shard_ids, pixel_results):
        for pixel in result.get("pixels", []):
            tile = tile_for_pixel(pixel["x"], pixel["y"])
            if owner_for_tile(tile)[0] == shard_id:
                key = f"{pixel['x']},{pixel['y']}"
                state[key] = pixel["color"]
                cache[key] = {"color": pixel["color"], "owner": pixel["owner"]}
    positions: dict[str, dict[str, int]] = {}
    for result in position_results:
        for position in result.get("positions", []):
            tile = tile_from_id(position["tile_id"])
            if owner_for_tile(tile)[0] != result.get("shard_id"):
                continue
            positions[position["tile_id"]] = {
                "epoch": position["epoch"], "sequence": position["last_sequence"],
            }
    return {"pixels": state, "positions": positions, "cache": cache}


async def commit_user_draw_action(operation_id: str) -> dict:
    """Complete or retry the shard write attached to a durable per-user action."""
    with ownership_db() as connection:
        action = connection.execute(
            "SELECT * FROM user_draw_actions WHERE operation_id=?", (operation_id,)
        ).fetchone()
    if action is None:
        raise ShardRequestError("coordinator", "draw action not found", 404)
    tile = tile_from_id(action["tile_id"])
    shard_id, epoch = ownership_for_tile(tile)
    result = await request_shard(shard_id, "POST", "/pixels", body={
        "x": action["x"], "y": action["y"], "tile_id": action["tile_id"],
        "color": action["color"], "owner": action["user_id"],
        "epoch": epoch, "operation_id": operation_id,
    })
    expected = {"status": "committed", "tile_id": action["tile_id"],
                "color": action["color"], "owner": action["user_id"]}
    if (any(result.get(field) != value for field, value in expected.items())
            or (not result.get("duplicate") and result.get("shard_id") != shard_id)):
        raise ShardRequestError(shard_id, "owner shard returned an invalid commit receipt", 502)
    with ownership_db() as connection:
        connection.execute(
            "UPDATE user_draw_actions SET shard_id=?, epoch=?, sequence=?, status='committed' WHERE operation_id=?",
            (shard_id, result["epoch"], result["sequence"], operation_id),
        )
        action = connection.execute(
            "SELECT user_id,action_order,tile_id,x,y,color,previous_pixel FROM user_draw_actions WHERE operation_id=?",
            (operation_id,),
        ).fetchone()
        add_undo_history(connection, action["user_id"], operation_id, action["action_order"], "draw", {
            "operation_id": operation_id, "tile_id": action["tile_id"],
            "x": action["x"], "y": action["y"], "color": action["color"],
            "previous_pixel": json.loads(action["previous_pixel"]) if action["previous_pixel"] else None,
        })
        journaled = connection.execute(
            "SELECT 1 FROM global_operations WHERE operation_id=?", (operation_id,)
        ).fetchone()
    if journaled:
        previous = json.loads(action["previous_pixel"]) if action["previous_pixel"] else None
        before = ({"x": action["x"], "y": action["y"], "color": previous["color"].upper(),
                   "owner": previous["owner"]} if previous else None)
        event = {
            "operation_id": operation_id, "operation_type": "draw", "user_id": action["user_id"],
            "tiles": [action["tile_id"]],
            "positions": [{"tile_id": action["tile_id"], "epoch": result["epoch"],
                           "sequence": result["sequence"]}],
            "details": {"x": action["x"], "y": action["y"], "color": action["color"]},
            "changes": [{"x": action["x"], "y": action["y"], "before": before,
                         "after": {"x": action["x"], "y": action["y"], "color": action["color"],
                                   "owner": action["user_id"]}}],
        }
        commit_global_operation(operation_id, event)
    return result


async def inspect_shard(shard_id: str, url: str) -> dict:
    result = {"shard_id": shard_id, "url": url}
    try:
        async with httpx.AsyncClient(timeout=SHARD_HEALTH_TIMEOUT) as client:
            response = await client.get(f"{url}/health")
            response.raise_for_status()
        health = response.json()
        if (
            not isinstance(health, dict)
            or health.get("shard_id") != shard_id
            or health.get("status") != "healthy"
        ):
            return {**result, "status": "unhealthy", "detail": "shard identity or health check mismatch"}
        return {
            **result,
            "status": "healthy",
            "database": health.get("database", "unknown"),
            "version": health.get("version", "unknown"),
        }
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Shard health check failed for %s at %s: %s", shard_id, url, exc)
        return {**result, "status": "unavailable", "detail": str(exc) or type(exc).__name__}


async def verify_shard_identity(shard_id: str, base_url: str) -> None:
    """Require both existing shard identity endpoints to identify the requested member."""
    try:
        async with httpx.AsyncClient(timeout=SHARD_HEALTH_TIMEOUT) as client:
            health_response = await client.get(f"{base_url}/health")
            health_response.raise_for_status()
            health = health_response.json()
            info_response = await client.get(f"{base_url}/info")
            info_response.raise_for_status()
            info = info_response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="shard is unavailable or returned invalid identity data") from exc
    if (not isinstance(health, dict) or health.get("shard_id") != shard_id
            or not isinstance(info, dict) or info.get("shard_id") != shard_id):
        raise HTTPException(status_code=409, detail="shard identity does not match requested shard_id")
    if health.get("status") != "healthy":
        raise HTTPException(status_code=503, detail="shard is not healthy")


@app.get("/health")
def coordinator_health() -> dict:
    return {"service": "coordinator", "status": "healthy"}


@app.get("/admin/shards")
async def shard_health_overview(x_admin_token: str | None = Header(default=None)) -> dict:
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    initial_ids = set(configured_shard_ids())
    configured = dict(configured_shards())
    registered = dict(registered_shards())
    target_pairs = configured_shards()
    target_ids = set(configured)
    target_pairs.extend((shard_id, url) for shard_id, url in sorted(registered.items())
                        if shard_id not in target_ids)
    targets = dict(target_pairs)
    memberships = {
        shard_id: ("configured" if shard_id in initial_ids else
                   "registered" if shard_id in registered else "health_only")
        for shard_id in targets
    }
    shards = await asyncio.gather(
        *(inspect_shard(shard_id, url) for shard_id, url in target_pairs)
    )
    return {"shards": [{**shard, "membership": memberships[shard["shard_id"]]} for shard in shards]}


class ShardRegistrationRequest(BaseModel):
    shard_id: str = Field(min_length=1, max_length=64)
    base_url: str = Field(min_length=1, max_length=2048)


class CheckpointCreateRequest(BaseModel):
    checkpoint_id: str | None = Field(default=None, min_length=1, max_length=100)


class CheckpointRestoreRequest(BaseModel):
    checkpoint_id: str | None = Field(default=None, min_length=1, max_length=100)
    expected_hash: str | None = Field(default=None, pattern=r"^[0-9A-Fa-f]{64}$")
    recovery_id: str | None = Field(default=None, min_length=1, max_length=100)


def pixel_snapshot_digest(tile_pixels: list[dict]) -> str:
    normalized = sorted(({"x": pixel["x"], "y": pixel["y"],
                          "color": pixel["color"].upper(), "owner": pixel["owner"]}
                         for pixel in tile_pixels), key=lambda item: (item["y"], item["x"]))
    payload = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def checkpoint_summary(row: sqlite3.Row) -> dict:
    manifest = json.loads(row["manifest_json"]) if row["manifest_json"] else None
    return {
        "checkpoint_id": row["checkpoint_id"], "status": row["status"],
        "created_at": row["created_at"], "completed_at": row["completed_at"],
        "commit_position": row["commit_position"], "canvas_hash": row["canvas_hash"],
        "error": row["error"], "shard_count": len(manifest["participants"]) if manifest else 0,
        "tile_count": len(manifest["tiles"]) if manifest else 0,
    }


async def create_coordinated_checkpoint(checkpoint_id: str) -> dict:
    """Capture verified per-tile shard snapshots under the coordinator write barrier."""
    with ownership_db() as connection:
        existing = connection.execute(
            "SELECT * FROM coordinated_checkpoints WHERE checkpoint_id=?", (checkpoint_id,)
        ).fetchone()
        if existing is not None and existing["status"] == "completed":
            return checkpoint_summary(existing)
        if existing is None:
            connection.execute(
                "INSERT INTO coordinated_checkpoints(checkpoint_id,status) VALUES(?,'preparing')",
                (checkpoint_id,),
            )
        else:
            connection.execute(
                "UPDATE coordinated_checkpoints SET status='preparing',commit_position=NULL,"
                "manifest_json=NULL,canvas_hash=NULL,error=NULL WHERE checkpoint_id=?",
                (checkpoint_id,),
            )
    try:
        state = await load_canvas_snapshot(read_only=True)
        shard_ids = routing_shard_ids()
        participants = [{"shard_id": shard_id, "base_url": shard_urls_by_id()[shard_id],
                         "status": "verified"} for shard_id in shard_ids]
        pixels_by_tile: dict[str, list[dict]] = {}
        for key, pixel in state["cache"].items():
            x, y = (int(part) for part in key.split(","))
            tile = tile_for_pixel(x, y)
            pixels_by_tile.setdefault(tile.tile_id, []).append({
                "x": x, "y": y, "color": pixel["color"].upper(), "owner": pixel["owner"],
            })
        tiles = []
        for tile_id, position in sorted(state["positions"].items()):
            tile = tile_from_id(tile_id)
            owner, epoch = ownership_for_tile_readonly(tile)
            if epoch != position["epoch"] or owner not in shard_ids:
                raise ValueError(f"ownership changed while checkpointing {tile_id}")
            captured_pixels = sorted(pixels_by_tile.get(tile_id, []), key=lambda item: (item["y"], item["x"]))
            receipt = await request_shard(owner, "POST", f"/tiles/{tile_id}/snapshots")
            if (receipt.get("tile_id") != tile_id or receipt.get("epoch") != epoch
                    or receipt.get("last_sequence") != position["sequence"]
                    or not isinstance(receipt.get("snapshot_id"), str)):
                raise ValueError(f"invalid shard snapshot receipt for {tile_id}")
            saved = await request_shard(
                owner, "GET", f"/tiles/{tile_id}/snapshots/{receipt['snapshot_id']}"
            )
            saved_pixels = saved.get("pixels") if isinstance(saved, dict) else None
            if (saved.get("snapshot_id") != receipt["snapshot_id"]
                    or saved.get("tile_id") != tile_id or saved.get("epoch") != epoch
                    or saved.get("last_sequence") != position["sequence"]
                    or not isinstance(saved_pixels, list)
                    or pixel_snapshot_digest(saved_pixels) != pixel_snapshot_digest(captured_pixels)):
                raise ValueError(f"missing, corrupt, or inconsistent shard snapshot for {tile_id}")
            tiles.append({
                "tile_id": tile_id, "shard_id": owner, "snapshot_id": receipt["snapshot_id"],
                "epoch": epoch, "sequence": position["sequence"],
                "pixels": captured_pixels, "digest": pixel_snapshot_digest(captured_pixels),
            })
        # Re-read ownership after shard snapshot creation. The lock prevents a
        # coordinator transfer cutover; this check also fails closed on DB drift.
        for entry in tiles:
            owner, epoch = ownership_for_tile_readonly(tile_from_id(entry["tile_id"]))
            if (owner, epoch) != (entry["shard_id"], entry["epoch"]):
                raise ValueError(f"ownership changed while checkpointing {entry['tile_id']}")
        manifest = {
            "version": 1, "checkpoint_id": checkpoint_id,
            "commit_position": latest_global_position(),
            "participants": participants, "tiles": tiles,
        }
        canvas_hash = canonical_canvas_hash(state["pixels"])
        with ownership_db() as connection:
            connection.execute(
                "UPDATE coordinated_checkpoints SET status='completed',completed_at=CURRENT_TIMESTAMP,"
                "commit_position=?,manifest_json=?,canvas_hash=?,error=NULL WHERE checkpoint_id=?",
                (manifest["commit_position"], json.dumps(manifest, separators=(",", ":")),
                 canvas_hash, checkpoint_id),
            )
            row = connection.execute(
                "SELECT * FROM coordinated_checkpoints WHERE checkpoint_id=?", (checkpoint_id,)
            ).fetchone()
        return checkpoint_summary(row)
    except Exception as exc:
        with ownership_db() as connection:
            connection.execute(
                "UPDATE coordinated_checkpoints SET status='failed',error=? WHERE checkpoint_id=? "
                "AND status='preparing'", (str(exc)[:1000], checkpoint_id),
            )
        raise


async def ensure_global_history_baseline() -> dict:
    with ownership_db() as connection:
        row = connection.execute(
            "SELECT * FROM coordinated_checkpoints WHERE status='completed' "
            "ORDER BY commit_position DESC,completed_at DESC LIMIT 1"
        ).fetchone()
    if row is not None:
        return checkpoint_summary(row)
    return await create_coordinated_checkpoint(f"history-base-{uuid.uuid4()}")


def replay_global_history(manifest: dict, operations: list[dict], through_position: int) -> dict[str, str]:
    """Replay coordinator commit order from a verified whole-canvas baseline."""
    if not isinstance(manifest, dict) or not isinstance(manifest.get("tiles"), list):
        raise ValueError("invalid coordinated checkpoint manifest")
    baseline_position = manifest.get("commit_position")
    if type(baseline_position) is not int or baseline_position < 0 or through_position < baseline_position:
        raise ValueError("invalid global history range")
    pixels_by_key: dict[str, dict] = {}
    tile_positions: dict[str, tuple[int, int]] = {}
    for tile in manifest["tiles"]:
        tile_id = tile.get("tile_id")
        if not isinstance(tile_id, str) or not isinstance(tile.get("pixels"), list):
            raise ValueError("invalid checkpoint tile")
        if pixel_snapshot_digest(tile["pixels"]) != tile.get("digest"):
            raise ValueError(f"checkpoint tile digest mismatch for {tile_id}")
        if (type(tile.get("epoch")) is not int or tile["epoch"] < 1
                or type(tile.get("sequence")) is not int or tile["sequence"] < 0):
            raise ValueError(f"invalid checkpoint cursor for {tile_id}")
        if tile_id in tile_positions:
            raise ValueError(f"duplicate checkpoint tile {tile_id}")
        tile_positions[tile_id] = (tile["epoch"], tile["sequence"])
        for pixel in tile["pixels"]:
            if (not isinstance(pixel, dict) or type(pixel.get("x")) is not int
                    or type(pixel.get("y")) is not int
                    or not isinstance(pixel.get("color"), str)
                    or re.fullmatch(r"#[0-9A-Fa-f]{6}", pixel["color"]) is None
                    or not isinstance(pixel.get("owner"), str) or not pixel["owner"]
                    or tile_for_pixel(pixel["x"], pixel["y"]).tile_id != tile_id):
                raise ValueError(f"checkpoint pixel is outside {tile_id}")
            key = f"{pixel['x']},{pixel['y']}"
            if key in pixels_by_key:
                raise ValueError(f"duplicate checkpoint coordinate {key}")
            pixels_by_key[key] = {"x": pixel["x"], "y": pixel["y"],
                                  "color": pixel["color"].upper(), "owner": pixel["owner"]}
    expected_position = baseline_position + 1
    seen_ids: set[str] = set()
    for event in operations:
        position = event.get("commit_position")
        if type(position) is not int or position != expected_position or position > through_position:
            raise ValueError(f"global history gap or invalid commit position at {position}")
        operation_id = event.get("operation_id")
        if not isinstance(operation_id, str) or not operation_id or operation_id in seen_ids:
            raise ValueError(f"invalid or duplicate global operation at {position}")
        seen_ids.add(operation_id)
        tiles = event.get("tiles")
        changes = event.get("changes")
        positions = event.get("positions")
        if (not isinstance(tiles, list) or not isinstance(changes, list)
                or not isinstance(positions, list)
                or any(not isinstance(tile_id, str) for tile_id in tiles)
                or len(tiles) != len(set(tiles))):
            raise ValueError(f"invalid global event at {position}")
        positioned_tiles: set[str] = set()
        for cursor in positions:
            if (not isinstance(cursor, dict) or not isinstance(cursor.get("tile_id"), str)
                    or cursor["tile_id"] not in tiles or type(cursor.get("epoch")) is not int
                    or type(cursor.get("sequence")) is not int):
                raise ValueError(f"invalid per-tile cursor at global position {position}")
            tile_id = cursor["tile_id"]
            old_epoch, old_sequence = tile_positions.get(tile_id, (1, 0))
            if cursor["epoch"] < old_epoch or cursor["sequence"] != old_sequence + 1:
                raise ValueError(f"per-tile history gap for {tile_id} at global position {position}")
            tile_positions[tile_id] = (cursor["epoch"], cursor["sequence"])
            positioned_tiles.add(tile_id)
        changed: set[str] = set()
        for change in changes:
            x, y = change.get("x"), change.get("y")
            if type(x) is not int or type(y) is not int:
                raise ValueError(f"invalid global pixel change at {position}")
            tile_id = tile_for_pixel(x, y).tile_id
            if tile_id not in tiles:
                raise ValueError(f"global event omits changed tile {tile_id} at {position}")
            key = f"{x},{y}"
            if key in changed:
                raise ValueError(f"duplicate global pixel change {key} at {position}")
            changed.add(key)
            before = change.get("before")
            current = pixels_by_key.get(key)
            if before is not None:
                if not isinstance(before, dict):
                    raise ValueError(f"invalid global before-state for {key} at {position}")
                before = {"x": x, "y": y, "color": before.get("color", "").upper(),
                          "owner": before.get("owner")}
            if current != before:
                raise ValueError(f"global before-state mismatch for {key} at {position}")
            after = change.get("after")
            if after is None:
                pixels_by_key.pop(key, None)
            else:
                if (not isinstance(after, dict) or after.get("x") != x or after.get("y") != y
                        or not isinstance(after.get("color"), str)
                        or re.fullmatch(r"#[0-9A-Fa-f]{6}", after["color"]) is None
                        or not isinstance(after.get("owner"), str) or not after["owner"]):
                    raise ValueError(f"invalid global after-state for {key} at {position}")
                pixels_by_key[key] = {"x": x, "y": y, "color": after["color"].upper(),
                                      "owner": after["owner"]}
        if any(tile_for_pixel(change["x"], change["y"]).tile_id not in positioned_tiles
               for change in changes):
            raise ValueError(f"global event has pixel changes without tile positions at {position}")
        expected_position += 1
    if expected_position != through_position + 1:
        raise ValueError(f"global history ends at {expected_position - 1}, expected {through_position}")
    return {key: pixel["color"] for key, pixel in pixels_by_key.items()}


async def replay_coordinated_checkpoint(checkpoint_id: str, through_position: int | None = None) -> dict:
    with ownership_db() as connection:
        row = connection.execute(
            "SELECT * FROM coordinated_checkpoints WHERE checkpoint_id=? AND status='completed'",
            (checkpoint_id,),
        ).fetchone()
        if row is None:
            raise ValueError("completed coordinated checkpoint not found")
        manifest = json.loads(row["manifest_json"])
        baseline = row["commit_position"]
        target = latest_global_position() if through_position is None else through_position
        if target > latest_global_position():
            raise ValueError("requested global history position is in the future")
        pending = connection.execute(
            "SELECT operation_id FROM global_operations WHERE status='pending' LIMIT 1"
        ).fetchone()
        if pending is not None:
            raise ShardRequestError("coordinator", "global operation recovery is pending", 503)
        rows = connection.execute(
            "SELECT event_json FROM global_operations WHERE status='committed' "
            "AND commit_position>? AND commit_position<=? ORDER BY commit_position",
            (baseline, target),
        ).fetchall()
    events = [json.loads(item["event_json"]) for item in rows]
    colors = replay_global_history(manifest, events, target)
    return {"checkpoint_id": checkpoint_id, "baseline_position": baseline,
            "through_position": target, "colors": colors,
            "hash": canonical_canvas_hash(colors), "pixels": len(colors)}


@app.post("/admin/checkpoints")
async def create_checkpoint(request: CheckpointCreateRequest,
                            x_admin_token: str | None = Header(default=None)) -> dict:
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    checkpoint_id = request.checkpoint_id or f"checkpoint-{uuid.uuid4()}"
    try:
        async with canvas_lock:
            assert_global_lane_open(checkpoint_id)
            with ownership_db() as connection:
                if connection.execute("SELECT 1 FROM global_operations WHERE status='pending' LIMIT 1").fetchone():
                    raise HTTPException(status_code=503, detail="global operation recovery pending")
                if connection.execute("SELECT 1 FROM clear_operations WHERE phase!='committed' LIMIT 1").fetchone():
                    raise HTTPException(status_code=503, detail="clear recovery pending")
                if connection.execute("SELECT 1 FROM undo_attempts WHERE status='pending' LIMIT 1").fetchone():
                    raise HTTPException(status_code=503, detail="undo recovery pending")
                if connection.execute("SELECT 1 FROM transfers LIMIT 1").fetchone():
                    raise HTTPException(status_code=503, detail="tile transfer pending")
            return await create_coordinated_checkpoint(checkpoint_id)
    except (ShardRequestError, ValueError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/admin/checkpoints")
def list_checkpoints(x_admin_token: str | None = Header(default=None)) -> dict:
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    with ownership_db() as connection:
        rows = connection.execute(
            "SELECT * FROM coordinated_checkpoints ORDER BY created_at DESC,checkpoint_id"
        ).fetchall()
    return {"checkpoints": [checkpoint_summary(row) for row in rows]}


@app.get("/admin/checkpoints/{checkpoint_id}")
def get_checkpoint(checkpoint_id: str, x_admin_token: str | None = Header(default=None)) -> dict:
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    with ownership_db() as connection:
        row = connection.execute(
            "SELECT * FROM coordinated_checkpoints WHERE checkpoint_id=?", (checkpoint_id,)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="checkpoint not found")
    summary = checkpoint_summary(row)
    summary["manifest"] = json.loads(row["manifest_json"]) if row["manifest_json"] else None
    return summary


@app.get("/admin/checkpoints/{checkpoint_id}/frame")
async def get_checkpoint_frame(checkpoint_id: str, through_position: int | None = None,
                               x_admin_token: str | None = Header(default=None)) -> dict:
    """Return a globally ordered replay frame based on durable coordinator positions."""
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    try:
        async with canvas_lock:
            replay = await replay_coordinated_checkpoint(checkpoint_id, through_position)
    except ShardRequestError as exc:
        raise HTTPException(status_code=503, detail=exc.detail) from exc
    except (ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {key: replay[key] for key in (
        "checkpoint_id", "baseline_position", "through_position", "colors", "hash", "pixels"
    )}


@app.get("/admin/checkpoint-recoveries/{recovery_id}")
def get_checkpoint_recovery(recovery_id: str,
                            x_admin_token: str | None = Header(default=None)) -> dict:
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    with ownership_db() as connection:
        row = connection.execute(
            "SELECT recovery_id,checkpoint_id,status,expected_hash,error,created_at,completed_at "
            "FROM checkpoint_recoveries WHERE recovery_id=?", (recovery_id,),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="checkpoint recovery not found")
    return dict(row)


@app.get("/admin/history")
def get_global_history(after_position: int = 0, limit: int = 100,
                       x_admin_token: str | None = Header(default=None)) -> dict:
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    if after_position < 0 or limit < 1 or limit > 1000:
        raise HTTPException(status_code=422, detail="invalid history page")
    with ownership_db() as connection:
        rows = connection.execute(
            "SELECT event_json FROM global_operations WHERE status='committed' "
            "AND commit_position>? ORDER BY commit_position LIMIT ?", (after_position, limit),
        ).fetchall()
        latest = connection.execute(
            "SELECT next_position-1 FROM global_history_state WHERE singleton=1"
        ).fetchone()[0]
        pending = connection.execute(
            "SELECT operation_id,operation_type FROM global_operations WHERE status='pending' LIMIT 1"
        ).fetchone()
    return {"after_position": after_position, "latest_position": latest,
            "events": [json.loads(row["event_json"]) for row in rows],
            "history_complete": pending is None,
            "pending_operation": dict(pending) if pending is not None else None}


@app.post("/admin/history/verify")
async def verify_global_history(request: Request,
                               x_admin_token: str | None = Header(default=None)) -> dict:
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    try:
        body = await request.json()
        if not isinstance(body, dict) or not isinstance(body.get("checkpoint_id"), str):
            raise ValueError("checkpoint_id is required")
        target = body.get("through_position")
        if target is not None and (type(target) is not int or target < 0):
            raise ValueError("through_position must be a nonnegative integer")
        async with canvas_lock:
            replay = await replay_coordinated_checkpoint(body["checkpoint_id"], target)
            live = await load_canvas_snapshot(read_only=True)
    except ShardRequestError as exc:
        raise HTTPException(status_code=503, detail=exc.detail) from exc
    except (ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    expected_hash = body.get("expected_hash")
    if expected_hash is not None and (not isinstance(expected_hash, str)
            or re.fullmatch(r"[0-9A-Fa-f]{64}", expected_hash) is None):
        raise HTTPException(status_code=422, detail="expected_hash must be a 64-character SHA-256 hex digest")
    live_hash = canonical_canvas_hash(live["pixels"])
    return {"checkpoint_id": replay["checkpoint_id"],
            "baseline_position": replay["baseline_position"],
            "through_position": replay["through_position"],
            "replayed_hash": replay["hash"], "live_hash": live_hash,
            "matches_live": replay["hash"] == live_hash,
            "matches_expected": (replay["hash"] == expected_hash.lower()
                                 if isinstance(expected_hash, str) else None),
            "pixels": replay["pixels"]}


async def read_tile_operations(shard_id: str, tile_id: str, after: int, through: int) -> list[dict]:
    operations: list[dict] = []
    cursor = after
    while cursor < through:
        page = await request_shard(shard_id, "GET", f"/tiles/{tile_id}/operations",
                                   params={"after": cursor, "limit": 1000})
        batch = page.get("operations")
        if not isinstance(batch, list) or not batch:
            raise ValueError(f"tile operation history is incomplete for {tile_id} after {cursor}")
        for operation in batch:
            if not isinstance(operation, dict) or type(operation.get("sequence")) is not int:
                raise ValueError(f"invalid tile operation history for {tile_id}")
            if operation["sequence"] > through:
                break
            operations.append(operation)
            cursor = operation["sequence"]
        if cursor <= after:
            raise ValueError(f"tile operation history did not advance for {tile_id}")
        after = cursor
    return operations


async def prepare_checkpoint_restore(checkpoint_id: str, expected_hash: str) -> dict:
    global_replay = await replay_coordinated_checkpoint(checkpoint_id)
    if global_replay["hash"] != expected_hash.lower():
        raise ValueError("expected_hash does not match the replayed global journal state")
    with ownership_db() as connection:
        checkpoint = connection.execute(
            "SELECT manifest_json FROM coordinated_checkpoints WHERE checkpoint_id=? AND status='completed'",
            (checkpoint_id,),
        ).fetchone()
    manifest = json.loads(checkpoint["manifest_json"])
    saved_tiles = {tile["tile_id"]: tile for tile in manifest["tiles"]}
    current = await load_canvas_snapshot(read_only=True)
    all_tiles = sorted(set(saved_tiles) | set(current["positions"]))
    plan_tiles = []
    replayed_colors: dict[str, str] = {}
    for tile_id in all_tiles:
        tile = tile_from_id(tile_id)
        owner, current_epoch = ownership_for_tile_readonly(tile)
        position = current["positions"].get(tile_id)
        if position is None:
            raise ValueError(f"current owner has no high-water cursor for {tile_id}")
        saved = saved_tiles.get(tile_id)
        baseline_epoch = saved["epoch"] if saved else 1
        baseline_sequence = saved["sequence"] if saved else 0
        baseline_pixels = saved["pixels"] if saved else []
        through_sequence = position["sequence"]
        if through_sequence < baseline_sequence or current_epoch < baseline_epoch:
            raise ValueError(f"current tile cursor precedes checkpoint baseline for {tile_id}")
        operations = await read_tile_operations(owner, tile_id, baseline_sequence, through_sequence)
        tile_pixels = replay_tile_history(
            tile_id, operations, through_sequence, baseline=baseline_pixels,
            baseline_sequence=baseline_sequence, baseline_epoch=baseline_epoch,
            through_epoch=current_epoch,
        )
        replayed_colors.update({key: value["color"] for key, value in tile_pixels.items()})
        plan_tiles.append({"tile_id": tile_id, "shard_id": owner,
                           "epoch": baseline_epoch, "sequence": baseline_sequence,
                           "pixels": baseline_pixels})
    if replayed_colors != global_replay["colors"]:
        raise ValueError("per-tile replay does not agree with the global journal state")
    return {"checkpoint_id": checkpoint_id,
            "through_position": global_replay["through_position"],
            "expected_hash": global_replay["hash"], "tiles": plan_tiles}


async def perform_checkpoint_restore(recovery_id: str) -> dict:
    with ownership_db() as connection:
        row = connection.execute(
            "SELECT * FROM checkpoint_recoveries WHERE recovery_id=?", (recovery_id,)
        ).fetchone()
    if row is None:
        raise ValueError("checkpoint recovery plan not found")
    if row["status"] == "complete":
        return {"recovery_id": recovery_id, "checkpoint_id": row["checkpoint_id"],
                "status": "complete", "expected_hash": row["expected_hash"]}
    plan = json.loads(row["plan_json"])
    try:
        for tile in plan["tiles"]:
            await request_shard(tile["shard_id"], "POST",
                                f"/tiles/{tile['tile_id']}/snapshots/coordinated", body={
                                    "checkpoint_id": plan["checkpoint_id"],
                                    "epoch": tile["epoch"], "last_sequence": tile["sequence"],
                                    "pixels": tile["pixels"],
                                })
        state = await load_canvas_snapshot(read_only=True, allow_recovery=True)
        restored_hash = canonical_canvas_hash(state["pixels"])
        if restored_hash != row["expected_hash"]:
            raise ValueError("restored canvas hash does not match the verified recovery hash")
        with ownership_db() as connection:
            connection.execute(
                "UPDATE checkpoint_recoveries SET status='complete',completed_at=CURRENT_TIMESTAMP,error=NULL "
                "WHERE recovery_id=? AND status='restoring'", (recovery_id,)
            )
        return {"recovery_id": recovery_id, "checkpoint_id": row["checkpoint_id"],
                "status": "complete", "expected_hash": restored_hash}
    except Exception as exc:
        with ownership_db() as connection:
            connection.execute(
                "UPDATE checkpoint_recoveries SET error=? WHERE recovery_id=? AND status='restoring'",
                (str(exc)[:1000], recovery_id),
            )
        raise


@app.post("/admin/checkpoints/restore")
async def restore_checkpoint(request: CheckpointRestoreRequest,
                             x_admin_token: str | None = Header(default=None)) -> dict:
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    if not request.checkpoint_id or not request.expected_hash:
        raise HTTPException(status_code=422, detail="checkpoint_id and expected_hash are required")
    recovery_id = request.recovery_id or f"restore-{uuid.uuid4()}"
    try:
        async with canvas_lock:
            plan = None
            with ownership_db() as connection:
                existing = connection.execute(
                    "SELECT * FROM checkpoint_recoveries WHERE recovery_id=?", (recovery_id,)
                ).fetchone()
                if existing is not None:
                    if (existing["checkpoint_id"] != request.checkpoint_id
                            or existing["expected_hash"].lower() != request.expected_hash.lower()):
                        raise HTTPException(status_code=409, detail="recovery ID conflicts with its stored plan")
                    if existing["status"] == "complete":
                        return {"recovery_id": recovery_id, "checkpoint_id": request.checkpoint_id,
                                "status": "complete", "expected_hash": existing["expected_hash"]}
                else:
                    if connection.execute(
                        "SELECT 1 FROM checkpoint_recoveries WHERE status='restoring' LIMIT 1"
                    ).fetchone():
                        raise HTTPException(status_code=503, detail="another checkpoint recovery is active")
                    for table, query in (
                        ("global operations", "SELECT 1 FROM global_operations WHERE status='pending' LIMIT 1"),
                        ("clear", "SELECT 1 FROM clear_operations WHERE phase!='committed' LIMIT 1"),
                        ("undo", "SELECT 1 FROM undo_attempts WHERE status='pending' LIMIT 1"),
                        ("transfer", "SELECT 1 FROM transfers LIMIT 1"),
                    ):
                        if connection.execute(query).fetchone():
                            raise HTTPException(status_code=503, detail=f"{table} recovery is pending")
                    plan = True
            if plan is True:
                prepared_plan = await prepare_checkpoint_restore(request.checkpoint_id,
                                                                 request.expected_hash)
                with ownership_db() as connection:
                    connection.execute(
                        "INSERT INTO checkpoint_recoveries(recovery_id,checkpoint_id,status,plan_json,expected_hash) "
                        "VALUES(?,?,'restoring',?,?)",
                        (recovery_id, request.checkpoint_id,
                         json.dumps(prepared_plan, separators=(",", ":")), request.expected_hash.lower()),
                    )
            try:
                return await perform_checkpoint_restore(recovery_id)
            except Exception as exc:
                detail = exc.detail if isinstance(exc, ShardRequestError) else str(exc)
                raise HTTPException(status_code=503, detail={
                    "recovery_id": recovery_id, "error": detail,
                }) from exc
    except HTTPException:
        raise
    except ShardRequestError as exc:
        raise HTTPException(status_code=503, detail=exc.detail) from exc
    except (ValueError, KeyError, TypeError, sqlite3.Error) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/admin/shards/register")
async def register_shard(request: ShardRegistrationRequest,
                         x_admin_token: str | None = Header(default=None)) -> dict:
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")

    shard_id = request.shard_id
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", shard_id):
        raise HTTPException(status_code=422, detail="invalid shard_id")
    base_url = request.base_url.rstrip("/")
    try:
        parsed = urlsplit(base_url)
        valid_port = parsed.port is None or 1 <= parsed.port <= 65535
    except ValueError:
        valid_port = False
        parsed = urlsplit("")
    if (any(character.isspace() for character in base_url)
            or parsed.scheme not in {"http", "https"} or not parsed.hostname or not valid_port
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment):
        raise HTTPException(status_code=422, detail="base_url must be an absolute HTTP(S) URL without credentials, query, or fragment")

    configured_urls = dict(configured_shards())
    if shard_id in configured_shard_ids():
        raise HTTPException(status_code=409, detail="configured shard members cannot be overwritten")
    if (shard_id in configured_urls
            and configured_urls[shard_id].rstrip("/") != base_url):
        raise HTTPException(status_code=409, detail="base_url conflicts with configured shard URL")
    existing = dict(registered_shards()).get(shard_id)
    if existing is not None and existing != base_url:
        raise HTTPException(status_code=409, detail="shard_id is already registered with a different URL")

    await verify_shard_identity(shard_id, base_url)
    with ownership_db() as connection:
        connection.commit()
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute("SELECT base_url FROM shard_members WHERE shard_id=?", (shard_id,)).fetchone()
        if row is not None and row["base_url"] != base_url:
            raise HTTPException(status_code=409, detail="shard_id is already registered with a different URL")
        connection.execute("INSERT OR IGNORE INTO shard_members(shard_id,base_url) VALUES(?,?)",
                           (shard_id, base_url))
    return {"status": "registered", "shard_id": shard_id, "base_url": base_url,
            "membership": "registered"}


@app.post("/admin/tiles/{x}/{y}/transfer")
async def transfer_endpoint(x: int, y: int, destination: str,
                            x_admin_token: str | None = Header(default=None)) -> dict:
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    try:
        tile = tile_for_pixel(x, y)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        return await transfer_tile(tile, destination)
    except ShardRequestError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc


@app.get("/")
def home(request: Request):
    token, _ = session_for(request.cookies.get(SESSION_COOKIE))
    response = FileResponse(Path(__file__).parent / "index.html")
    set_session_cookie(response, token)
    return response


@app.get("/admin/timelapse", include_in_schema=False)
def timelapse_demo_page():
    return FileResponse(Path(__file__).parent / "timelapse.html")


@app.get("/admin/fault-demo", include_in_schema=False)
def fault_demo_page():
    return FileResponse(Path(__file__).parent / "fault_demo.html")


@app.get("/state")
async def get_state(request: Request):
    token, _ = session_for(request.cookies.get(SESSION_COOKIE))
    try:
        async with canvas_lock:
            state = await load_canvas_snapshot()
            pixels.clear()
            pixels.update(state["cache"])
    except (ShardRequestError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="canvas storage is unavailable") from exc
    response = JSONResponse({"pixels": state["pixels"], "positions": state["positions"]})
    set_session_cookie(response, token)
    return response


@app.get("/hash")
async def get_canvas_hash():
    """Return a placement-independent SHA-256 hash of visible canvas pixels."""
    try:
        async with canvas_lock:
            state = await load_canvas_snapshot()
    except (ShardRequestError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="canvas storage is unavailable") from exc
    return {
        "algorithm": "sha256",
        "serialization": "collaborative-pixel-canvas-v1; tile row-major, local y/x; uppercase #RRGGBB; colors only",
        "pixels": len(state["pixels"]),
        "hash": canonical_canvas_hash(state["pixels"]),
    }


@app.post("/admin/hash/verify")
async def verify_canvas_hash(request: Request, x_admin_token: str | None = Header(default=None)):
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="request body must be JSON") from exc
    expected_hash = body.get("expected_hash") if isinstance(body, dict) else None
    if (not isinstance(expected_hash, str) or len(expected_hash) != 64
            or any(character not in "0123456789abcdefABCDEF" for character in expected_hash)):
        raise HTTPException(status_code=422, detail="expected_hash must be a 64-character SHA-256 hex digest")
    expected_hash = expected_hash.lower()
    try:
        async with canvas_lock:
            state = await load_canvas_snapshot(read_only=True)
    except (ShardRequestError, ValueError, sqlite3.Error) as exc:
        raise HTTPException(status_code=503, detail="canvas storage is unavailable") from exc
    computed_hash = canonical_canvas_hash(state["pixels"])
    return {"algorithm": "sha256", "expected_hash": expected_hash,
            "computed_hash": computed_hash, "matches": computed_hash == expected_hash}


def replay_tile_history(tile_id: str, operations: list[dict], through_sequence: int,
                        baseline: list[dict] | None = None, baseline_sequence: int = 0,
                        baseline_epoch: int = 1, through_epoch: int | None = None) -> dict[str, dict]:
    """Rebuild one tile from a validated snapshot baseline and ordered log suffix."""
    def valid_color(value: object) -> bool:
        return isinstance(value, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", value) is not None

    pixels: dict[str, dict] = {}
    for pixel in baseline or []:
        if (not isinstance(pixel, dict) or type(pixel.get("x")) is not int
                or type(pixel.get("y")) is not int or not valid_color(pixel.get("color"))
                or not isinstance(pixel.get("owner"), str) or not pixel["owner"]
                or tile_for_pixel(pixel["x"], pixel["y"]).tile_id != tile_id):
            raise ValueError(f"invalid replay snapshot baseline for {tile_id}")
        pixels[f"{pixel['x']},{pixel['y']}"] = {
            "color": pixel["color"].upper(), "owner": pixel["owner"],
        }
    seen_ids: set[str] = set()
    sequence = baseline_sequence
    last_epoch = baseline_epoch
    for operation in operations:
        if not isinstance(operation, dict):
            raise ValueError(f"invalid replay operation for {tile_id}")
        operation_id = operation.get("operation_id")
        event_sequence = operation.get("sequence")
        epoch = operation.get("epoch")
        payload = operation.get("payload")
        if type(event_sequence) is int and event_sequence > through_sequence:
            break
        if not isinstance(operation_id, str) or not operation_id:
            raise ValueError(f"invalid replay operation ID for {tile_id} at sequence {event_sequence}")
        if operation_id in seen_ids:
            raise ValueError(f"duplicate replay operation ID for {tile_id}: {operation_id}")
        if (type(event_sequence) is not int or event_sequence != sequence + 1
                or type(epoch) is not int or epoch < last_epoch
                or (through_epoch is not None and epoch > through_epoch)):
            raise ValueError(f"invalid replay history for {tile_id} at sequence {event_sequence}")
        seen_ids.add(operation_id)
        sequence = event_sequence
        last_epoch = epoch
        if isinstance(payload, list) and len(payload) == 5:
            x, y, operation_tile, color, owner = payload
            if (type(x) is not int or type(y) is not int or operation_tile != tile_id
                    or tile_for_pixel(x, y).tile_id != tile_id or not valid_color(color)
                    or not isinstance(owner, str) or not owner):
                raise ValueError(f"invalid draw replay event for {tile_id}")
            pixels[f"{x},{y}"] = {"color": color.upper(), "owner": owner}
        elif isinstance(payload, dict) and payload.get("kind") == "clear":
            coordinates = payload.get("coordinates")
            user_id = payload.get("user_id")
            clear_all = payload.get("clear_all", False)
            if (not isinstance(user_id, str) or not isinstance(coordinates, list)
                    or type(clear_all) is not bool):
                raise ValueError(f"invalid Clear replay event for {tile_id}")
            for point in coordinates:
                if (not isinstance(point, dict) or type(point.get("x")) is not int
                        or type(point.get("y")) is not int
                        or tile_for_pixel(point["x"], point["y"]).tile_id != tile_id):
                    raise ValueError(f"invalid Clear replay event for {tile_id}")
                key = f"{point['x']},{point['y']}"
                if clear_all or pixels.get(key, {}).get("owner") == payload.get("user_id"):
                    pixels.pop(key, None)
        elif isinstance(payload, dict) and payload.get("kind") == "undo":
            if (payload.get("outcome") not in ("undone", "skipped")
                    or not isinstance(payload.get("user_id"), str)
                    or type(payload.get("x")) is not int or type(payload.get("y")) is not int
                    or tile_for_pixel(payload["x"], payload["y"]).tile_id != tile_id
                    or not valid_color(payload.get("expected_color"))):
                raise ValueError(f"invalid Undo replay event for {tile_id}")
            previous = payload.get("previous_pixel")
            if previous is not None and (
                not isinstance(previous, dict) or previous.get("x") != payload["x"]
                or previous.get("y") != payload["y"] or not valid_color(previous.get("color"))
                or not isinstance(previous.get("owner"), str) or not previous["owner"]
            ):
                raise ValueError(f"invalid Undo replay event for {tile_id}")
            if payload.get("outcome") == "undone":
                key = f"{payload['x']},{payload['y']}"
                current = pixels.get(key)
                if (current and current["owner"] == payload.get("user_id")
                        and current["color"] == payload.get("expected_color")):
                    previous = payload.get("previous_pixel")
                    if previous is None:
                        pixels.pop(key, None)
                    else:
                        pixels[key] = {"color": previous["color"].upper(), "owner": previous["owner"]}
        elif isinstance(payload, dict) and payload.get("kind") == "undo_clear":
            restored = payload.get("restored_pixels")
            user_id = payload.get("user_id")
            if not isinstance(restored, list) or not isinstance(user_id, str) or not user_id:
                raise ValueError(f"invalid Clear-Undo replay event for {tile_id}")
            for pixel in restored:
                if (not isinstance(pixel, dict) or type(pixel.get("x")) is not int
                        or type(pixel.get("y")) is not int or not valid_color(pixel.get("color"))
                        or pixel.get("owner") != user_id
                        or tile_for_pixel(pixel["x"], pixel["y"]).tile_id != tile_id):
                    raise ValueError(f"invalid Clear-Undo replay event for {tile_id}")
                key = f"{pixel['x']},{pixel['y']}"
                if key in pixels:
                    raise ValueError(f"invalid Clear-Undo replay event for {tile_id}")
                pixels[key] = {
                    "color": pixel["color"].upper(), "owner": pixel["owner"],
                }
        else:
            raise ValueError(f"unknown replay event for {tile_id} at sequence {sequence}")
    if sequence != through_sequence:
        raise ValueError(f"replay history for {tile_id} ends at {sequence}, expected {through_sequence}")
    return pixels


async def replay_canvas_checkpoint(checkpoint: dict[str, dict] | None = None) -> tuple[dict[str, str], list[dict]]:
    """Assemble a canvas from independently selected per-tile log prefixes."""
    position_results = await asyncio.gather(
        *(request_shard(shard_id, "GET", "/tiles/positions") for shard_id in routing_shard_ids())
    )
    available: dict[str, tuple[str, int, int]] = {}
    for result in position_results:
        shard_id = result.get("shard_id")
        for position in result.get("positions", []):
            tile = tile_from_id(position["tile_id"])
            owner, epoch = ownership_for_tile_readonly(tile)
            if owner == shard_id:
                available[tile.tile_id] = (owner, epoch, position["last_sequence"])
    requested = checkpoint if checkpoint is not None else {
        tile_id: {"epoch": epoch, "sequence": sequence}
        for tile_id, (_, epoch, sequence) in available.items()
    }
    if not isinstance(requested, dict):
        raise ValueError("checkpoint must map tile IDs to epoch and sequence")
    if set(requested) != set(available):
        raise ValueError("checkpoint must define a cut for every currently initialized tile")
    colors: dict[str, str] = {}
    contexts: list[dict] = []
    for tile_id, target in sorted(requested.items()):
        if tile_id not in available or not isinstance(target, dict):
            raise ValueError(f"checkpoint references unavailable tile {tile_id}")
        shard_id, current_epoch, current_sequence = available[tile_id]
        target_epoch, target_sequence = target.get("epoch"), target.get("sequence")
        if (type(target_epoch) is not int or target_epoch != current_epoch
                or type(target_sequence) is not int or not 0 <= target_sequence <= current_sequence):
            raise ValueError(f"invalid checkpoint position for {tile_id}")
        snapshots = await request_shard(
            shard_id, "GET", f"/tiles/{tile_id}/snapshots"
        )
        if not isinstance(snapshots, dict):
            raise ValueError(f"invalid snapshot history response for {tile_id}")
        snapshot_rows = snapshots.get("snapshots")
        if snapshots.get("tile_id") != tile_id or not isinstance(snapshot_rows, list):
            raise ValueError(f"invalid snapshot history response for {tile_id}")
        for snapshot in snapshot_rows:
            if (not isinstance(snapshot, dict) or not isinstance(snapshot.get("snapshot_id"), str)
                    or type(snapshot.get("last_sequence")) is not int
                    or snapshot["last_sequence"] < 0 or type(snapshot.get("epoch")) is not int
                    or snapshot["epoch"] < 1 or not isinstance(snapshot.get("pixels"), list)):
                raise ValueError(f"invalid snapshot history response for {tile_id}")
        candidates = [snapshot for snapshot in snapshot_rows
                      if snapshot["last_sequence"] <= target_sequence
                      and snapshot["epoch"] <= target_epoch]
        baseline = max(candidates, key=lambda item: item["last_sequence"], default=None)
        baseline_sequence = baseline["last_sequence"] if baseline else 0
        baseline_epoch = baseline["epoch"] if baseline else 1
        operations: list[dict] = []
        after = baseline_sequence
        while after < target_sequence:
            page = await request_shard(shard_id, "GET", f"/tiles/{tile_id}/operations",
                                       params={"after": after, "limit": 1000})
            batch = page.get("operations", [])
            if not isinstance(batch, list):
                raise ValueError(f"invalid operation history response for {tile_id}")
            operations.extend(batch)
            if not batch:
                break
            next_after = batch[-1].get("sequence") if isinstance(batch[-1], dict) else None
            if type(next_after) is not int or next_after <= after:
                raise ValueError(f"invalid operation history response for {tile_id}")
            after = next_after
        replayed = replay_tile_history(
            tile_id, operations, target_sequence,
            baseline=baseline.get("pixels", []) if baseline else None,
            baseline_sequence=baseline_sequence, baseline_epoch=baseline_epoch,
            through_epoch=target_epoch,
        )
        colors.update({key: value["color"] for key, value in replayed.items()})
        contexts.append({"tile_id": tile_id, "owner": shard_id,
                         "epoch": target_epoch, "sequence": target_sequence})
    return colors, contexts


@app.post("/admin/replay/verify")
async def verify_replay_checkpoint(request: Request, x_admin_token: str | None = Header(default=None)) -> dict:
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="request body must be JSON") from exc
    expected_hash = body.get("expected_hash") if isinstance(body, dict) else None
    if (not isinstance(expected_hash, str) or len(expected_hash) != 64
            or any(character not in "0123456789abcdefABCDEF" for character in expected_hash)):
        raise HTTPException(status_code=422, detail="expected_hash must be a 64-character SHA-256 hex digest")
    try:
        async with canvas_lock:
            assert_global_lane_open("admin-replay-read")
            colors, contexts = await replay_canvas_checkpoint(body.get("checkpoint"))
    except ShardRequestError as exc:
        raise HTTPException(status_code=503, detail=exc.detail) from exc
    except (ValueError, KeyError, TypeError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    computed_hash = canonical_canvas_hash(colors)
    return {"algorithm": "sha256", "expected_hash": expected_hash.lower(),
            "computed_hash": computed_hash, "matches": computed_hash == expected_hash.lower(),
            "pixels": len(colors), "tile_context": contexts if computed_hash != expected_hash.lower() else []}


@app.get("/undo/state")
async def get_undo_state(request: Request):
    token, user_id = session_for(request.cookies.get(SESSION_COOKIE))
    response = JSONResponse({"available": undo_history_count(user_id), "limit": 10})
    set_session_cookie(response, token)
    return response


@app.post("/draw")
async def draw(request: DrawRequest, http_request: Request):
    token, user_id = session_for(http_request.cookies.get(SESSION_COOKIE))
    tile = tile_for_pixel(request.x, request.y)
    color = request.color.upper()
    operation_id = request.operation_id or str(uuid.uuid4())
    key = f"{request.x},{request.y}"
    try:
        async with canvas_lock:
            assert_global_lane_open(operation_id)
            with ownership_db() as connection:
                if connection.execute("SELECT 1 FROM clear_operations WHERE phase != 'committed' LIMIT 1").fetchone():
                    raise HTTPException(status_code=503, detail="clear recovery pending; retry later")
                if connection.execute("SELECT 1 FROM undo_attempts WHERE status='pending' LIMIT 1").fetchone():
                    raise HTTPException(status_code=503, detail="undo recovery pending; retry its operation ID")
            transfer = pending_transfer(tile.tile_id)
            if transfer is not None and transfer["phase"] != "preparing":
                raise HTTPException(status_code=503, detail="tile transfer pending; retry later")
            shard_id, epoch = ownership_for_tile(tile)
            with ownership_db() as connection:
                action = connection.execute(
                    "SELECT * FROM user_draw_actions WHERE operation_id=?", (operation_id,)
                ).fetchone()
            await ensure_global_history_baseline()
            if action is not None:
                if (action["user_id"] != user_id or action["x"] != request.x
                        or action["y"] != request.y or action["color"] != color):
                    raise HTTPException(status_code=409, detail="draw operation ID reused with different action")
                if action["status"] == "pending":
                    begin_global_operation(operation_id, "draw", user_id, {
                        "x": request.x, "y": request.y, "color": color, "tile_id": tile.tile_id,
                    })
            else:
                shard_pixels = await request_shard(shard_id, "GET", "/pixels")
                prior = next((record for record in shard_pixels.get("pixels", [])
                              if record.get("x") == request.x and record.get("y") == request.y), None)
                with ownership_db() as connection:
                    row = connection.execute(
                        "SELECT next_action FROM user_action_counters WHERE user_id=?", (user_id,)
                    ).fetchone()
                    action_order = row["next_action"] if row else 1
                    connection.execute(
                        "INSERT INTO user_action_counters(user_id,next_action) VALUES(?,?) "
                        "ON CONFLICT(user_id) DO UPDATE SET next_action=excluded.next_action",
                        (user_id, action_order + 1),
                    )
                    connection.execute(
                        """INSERT INTO user_draw_actions(
                            operation_id,user_id,action_order,shard_id,tile_id,x,y,color,
                            previous_pixel,epoch,status) VALUES(?,?,?,?,?,?,?,?,?,?,'pending')""",
                        (operation_id, user_id, action_order, shard_id, tile.tile_id,
                         request.x, request.y, color, json.dumps(prior) if prior else None, epoch),
                    )
                begin_global_operation(operation_id, "draw", user_id, {
                    "x": request.x, "y": request.y, "color": color, "tile_id": tile.tile_id,
                })
            committed = await commit_user_draw_action(operation_id)
            if not committed.get("duplicate"):
                pixels[key] = {"color": color, "owner": user_id}
                await manager.broadcast({"type": "draw", "x": request.x, "y": request.y, "color": color,
                                         "tile_id": tile.tile_id, "epoch": committed["epoch"],
                                         "sequence": committed["sequence"]})
                await manager.broadcast_user_state(user_id, undo_history_count(user_id))
    except ShardRequestError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    response = JSONResponse({
        "status": "ok", "x": request.x, "y": request.y, "color": color,
        "tile_id": tile.tile_id, "shard_id": shard_id,
        "operation_id": operation_id, "epoch": committed.get("epoch", 1), "sequence": committed.get("sequence"),
    })
    set_session_cookie(response, token)
    return response


@app.post("/undo")
async def undo_last_draw(request: Request, x_operation_id: str | None = Header(default=None)):
    token, user_id = session_for(request.cookies.get(SESSION_COOKIE))
    attempt_id = x_operation_id or str(uuid.uuid4())
    if not attempt_id or len(attempt_id) > 100:
        raise HTTPException(status_code=422, detail="invalid undo operation ID")
    try:
        async with canvas_lock:
            assert_global_lane_open(attempt_id)
            with ownership_db() as connection:
                if connection.execute("SELECT 1 FROM clear_operations WHERE phase != 'committed' LIMIT 1").fetchone():
                    raise HTTPException(status_code=503, detail="clear recovery pending; retry later")
            with ownership_db() as connection:
                attempt = connection.execute(
                    "SELECT * FROM undo_attempts WHERE attempt_id=?", (attempt_id,)
                ).fetchone()
                if attempt is not None and attempt["user_id"] != user_id:
                    raise HTTPException(status_code=409, detail="undo operation ID belongs to another session")
                if attempt is not None and attempt["status"] == "complete":
                    result = json.loads(attempt["response"])
                else:
                    pending = connection.execute(
                        "SELECT attempt_id FROM undo_attempts WHERE user_id=? AND status='pending' "
                        "AND attempt_id<>? LIMIT 1", (user_id, attempt_id),
                    ).fetchone()
                    if pending is not None:
                        raise HTTPException(status_code=503, detail="an earlier undo is pending; retry its operation ID")
                    if attempt is None:
                        connection.execute(
                            "INSERT INTO undo_attempts(attempt_id,user_id,status) VALUES(?,?,'pending')",
                            (attempt_id, user_id),
                        )
                    result = None
            if result is None:
                with ownership_db() as connection:
                    if attempt is not None and attempt["target_operation_id"]:
                        history = connection.execute(
                            "SELECT * FROM user_undo_history WHERE user_id=? AND action_id=?",
                            (user_id, attempt["target_operation_id"]),
                        ).fetchone()
                    else:
                        history = connection.execute(
                            "SELECT * FROM user_undo_history WHERE user_id=? AND status='undoable' "
                            "ORDER BY action_order DESC LIMIT 1", (user_id,),
                        ).fetchone()
                await ensure_global_history_baseline()
                target_operation_id = history["action_id"] if history is not None else None
                begin_global_operation(attempt_id, "undo", user_id, {
                    "target_operation_id": target_operation_id,
                    "action_type": history["action_type"] if history is not None else None,
                })
                global_changes: list[dict] = []
                global_positions: list[dict] = []
                global_tiles: set[str] = set()
                if history is None:
                    action = None
                    result = {"status": "nothing_to_undo", "operation_id": attempt_id,
                              "undo_available": 0}
                    target_operation_id = None
                else:
                    action = None
                    target_operation_id = history["action_id"]
                    with ownership_db() as connection:
                        connection.execute(
                            "UPDATE undo_attempts SET target_operation_id=?,action_type=?,action_payload=? "
                            "WHERE attempt_id=? AND user_id=?",
                            (target_operation_id, history["action_type"], history["payload"], attempt_id, user_id),
                        )
                    if history["action_type"] == "draw":
                        with ownership_db() as connection:
                            action = connection.execute(
                                "SELECT * FROM user_draw_actions WHERE operation_id=?",
                                (history["action_id"],),
                            ).fetchone()
                        if action is None:
                            raise HTTPException(status_code=503, detail="undo history is incomplete; retry later")
                        if action["status"] == "pending":
                            await commit_user_draw_action(action["operation_id"])
                            with ownership_db() as connection:
                                action = connection.execute(
                                    "SELECT * FROM user_draw_actions WHERE operation_id=?",
                                    (action["operation_id"],),
                                ).fetchone()
                        tile = tile_from_id(action["tile_id"])
                        transfer = pending_transfer(tile.tile_id)
                        if transfer is not None and transfer["phase"] != "preparing":
                            raise HTTPException(status_code=503, detail="tile transfer pending; retry later")
                        shard_id, epoch = ownership_for_tile(tile)
                        undo_id = f"undo-{hashlib.sha256(attempt_id.encode()).hexdigest()}"
                        result = await request_shard(shard_id, "POST", "/undo", body={
                            "x": action["x"], "y": action["y"], "tile_id": action["tile_id"],
                            "owner": user_id, "epoch": epoch,
                            "action_operation_id": action["operation_id"],
                            "operation_id": undo_id, "expected_color": action["color"],
                            "previous_pixel": json.loads(action["previous_pixel"])
                                if action["previous_pixel"] else None,
                        })
                        if (result.get("status") not in {"undone", "skipped"}
                                or result.get("operation_id") != undo_id
                                or result.get("tile_id") != action["tile_id"]
                                or type(result.get("sequence")) is not int):
                            raise ShardRequestError(shard_id, "owner shard returned an invalid undo receipt", 502)
                        if result["status"] == "undone":
                            restored = result.get("previous_pixel")
                            if restored is None:
                                pixels.pop(f"{action['x']},{action['y']}", None)
                            else:
                                pixels[f"{action['x']},{action['y']}"] = {
                                    "color": restored["color"].upper(), "owner": restored["owner"],
                                }
                            global_changes.append({
                                "x": action["x"], "y": action["y"],
                                "before": {"x": action["x"], "y": action["y"],
                                           "color": action["color"].upper(), "owner": user_id},
                                "after": ({"x": action["x"], "y": action["y"],
                                           "color": restored["color"].upper(), "owner": restored["owner"]}
                                          if restored is not None else None),
                            })
                        global_positions = [{"tile_id": action["tile_id"], "epoch": result["epoch"],
                                             "sequence": result["sequence"]}]
                        global_tiles.add(action["tile_id"])
                    elif history["action_type"] == "clear":
                        clear_payload = json.loads(history["payload"])
                        positions = {item["tile_id"]: item["sequence"] for item in clear_payload["positions"]}
                        grouped: dict[str, list[dict]] = {}
                        for pixel in clear_payload["pixels"]:
                            tile = tile_for_pixel(pixel["x"], pixel["y"])
                            grouped.setdefault(tile.tile_id, []).append({
                                "x": pixel["x"], "y": pixel["y"], "owner": pixel["owner"],
                                "color": pixel["color"], "clear_sequence": positions[tile.tile_id],
                            })
                        undo_id = f"undo-clear-{hashlib.sha256(attempt_id.encode()).hexdigest()}"
                        tile_results = []
                        for tile_id, restore_pixels in sorted(grouped.items()):
                            tile = tile_from_id(tile_id)
                            transfer = pending_transfer(tile_id)
                            if transfer is not None:
                                raise HTTPException(status_code=503, detail="tile transfer pending; retry later")
                            shard_id, epoch = ownership_for_tile(tile)
                            tile_results.append(await request_shard(shard_id, "POST",
                                f"/tiles/{tile_id}/undo-clear", body={
                                    "operation_id": undo_id, "clear_operation_id": clear_payload["operation_id"],
                                    "owner": user_id, "epoch": epoch, "pixels": restore_pixels,
                                }))
                        if any(item.get("status") != "restored" for item in tile_results):
                            raise ShardRequestError("coordinator", "invalid undo Clear receipt", 502)
                        restored_count = sum(item["restored"] for item in tile_results)
                        skipped_count = sum(item["skipped"] for item in tile_results)
                        result = {"status": "undone" if skipped_count == 0 else "partially_skipped",
                                  "operation_id": attempt_id, "clear_operation_id": clear_payload["operation_id"],
                                  "restored": restored_count, "skipped": skipped_count,
                                  "positions": [{"tile_id": item["tile_id"], "epoch": item["epoch"],
                                                 "sequence": item["sequence"]} for item in tile_results]}
                        global_positions = result["positions"]
                        global_tiles.update(item["tile_id"] for item in tile_results)
                        for item in tile_results:
                            global_changes.extend({"x": pixel["x"], "y": pixel["y"], "before": None,
                                                   "after": {"x": pixel["x"], "y": pixel["y"],
                                                             "color": pixel["color"].upper(),
                                                             "owner": pixel["owner"]}}
                                                  for pixel in item.get("restored_pixels", []))
                    else:
                        raise HTTPException(status_code=409, detail="unknown undo history action")
                    result = {**result, "undo_available": undo_history_count(user_id) - 1}
                commit_global_operation(attempt_id, {
                    "operation_id": attempt_id, "operation_type": "undo", "user_id": user_id,
                    "tiles": sorted(global_tiles), "positions": global_positions,
                    "details": {"target_operation_id": target_operation_id,
                                "action_type": history["action_type"] if history is not None else None},
                    "changes": global_changes,
                })
                if history is not None and history["action_type"] == "clear":
                    state = await load_canvas_snapshot()
                    pixels.clear()
                    pixels.update(state["cache"])
                with ownership_db() as connection:
                    if target_operation_id is not None:
                        connection.execute(
                            "UPDATE user_draw_actions SET undone=1 WHERE operation_id=?",
                            (target_operation_id,),
                        )
                        connection.execute(
                            "UPDATE user_undo_history SET status='consumed' WHERE action_id=? AND user_id=?",
                            (target_operation_id, user_id),
                        )
                    connection.execute(
                        "UPDATE undo_attempts SET status='complete',target_operation_id=?,response=? "
                        "WHERE attempt_id=?",
                        (target_operation_id, json.dumps(result), attempt_id),
                    )
                if action is not None:
                    await manager.broadcast({
                        "type": "undo", "x": result["x"], "y": result["y"],
                        "tile_id": result["tile_id"], "epoch": result["epoch"],
                        "sequence": result["sequence"], "outcome": result["status"],
                        "pixel": result.get("previous_pixel"),
                    })
                elif history is not None and history["action_type"] == "clear":
                    state = await load_canvas_snapshot()
                    await manager.broadcast_canvas_state(state)
                await manager.broadcast_user_state(user_id, undo_history_count(user_id))
    except ShardRequestError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    response = JSONResponse(result)
    set_session_cookie(response, token)
    return response


async def perform_clear(operation_id: str, user_id: str, clear_all: bool = False) -> dict:
    shard_ids = routing_shard_ids()
    try:
        async with canvas_lock:
            assert_global_lane_open(operation_id)
            with ownership_db() as connection:
                if connection.execute("SELECT 1 FROM transfers LIMIT 1").fetchone():
                    raise HTTPException(status_code=503, detail="tile transfer pending; retry later")
                if connection.execute("SELECT 1 FROM undo_attempts WHERE status='pending' LIMIT 1").fetchone():
                    raise HTTPException(status_code=503, detail="undo recovery pending; retry its operation ID")
            with ownership_db() as connection:
                old = connection.execute("SELECT user_id, phase, coordinates, history_finalized, positions, previous_pixels, clear_all FROM clear_operations WHERE operation_id=?", (operation_id,)).fetchone()
                if old and (old["user_id"] != user_id or bool(old["clear_all"]) != clear_all):
                    raise HTTPException(status_code=409, detail="operation ID already belongs to another session")
                if old is None and connection.execute(
                    "SELECT 1 FROM clear_operations WHERE phase != 'committed' LIMIT 1"
                ).fetchone():
                    raise HTTPException(status_code=503, detail="clear recovery pending; retry later")
                already_committed = old is not None and old["phase"] == "committed" and old["history_finalized"]
                journal_row = connection.execute(
                    "SELECT 1 FROM global_operations WHERE operation_id=?", (operation_id,)
                ).fetchone()
            intent = {"operation": "clear", "participants": shard_ids}
            if clear_all:
                intent["clear_all"] = True
            if not already_committed:
                await ensure_global_history_baseline()
                begin_global_operation(operation_id, "clear", user_id, intent)
            elif journal_row is not None:
                begin_global_operation(operation_id, "clear", user_id, intent)
            if already_committed:
                result = {"coordinates": json.loads(old["coordinates"]),
                          "positions": json.loads(old["positions"] or "[]"),
                          "previous_pixels": json.loads(old["previous_pixels"] or "[]")}
            committed_coordinates = json.loads(old["coordinates"]) if already_committed else None
            with ownership_db() as connection:
                connection.execute(
                    "INSERT OR IGNORE INTO clear_operations(operation_id,user_id,participants,phase,clear_all) "
                    "VALUES(?,?,?,'preparing',?)",
                    (operation_id, user_id, json.dumps(shard_ids), int(clear_all)),
                )
            if already_committed:
                coordinates = [list(point) for point in committed_coordinates]
            else:
                result = await finish_clear(operation_id)
                coordinates = [list(point) for point in result["coordinates"]]
            if not already_committed or journal_row is not None:
                commit_clear_global_event(operation_id, result)
            try:
                refreshed = await load_pixels_from_shards()
                pixels.clear()
                pixels.update(refreshed)
            except (ShardRequestError, ValueError):
                # All commit receipts were already validated, so the Clear
                # succeeded even if an unrelated state read is temporarily down.
                for x, y in coordinates:
                    pixels.pop(f"{x},{y}", None)
            if not already_committed:
                await manager.broadcast({"type": "clear", "pixels": coordinates,
                                         "positions": result["positions"]})
            if not clear_all:
                await manager.broadcast_user_state(user_id, undo_history_count(user_id))
    except ShardRequestError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    return {"status": "ok", "cleared": len(coordinates), "operation_id": operation_id}


@app.delete("/clear")
async def clear_my_pixels(request: Request):
    token, user_id = session_for(request.cookies.get(SESSION_COOKIE))
    operation_id = request.headers.get("X-Operation-ID") or str(uuid.uuid4())
    result = await perform_clear(operation_id, user_id)
    response = JSONResponse(result)
    set_session_cookie(response, token)
    return response


@app.post("/admin/clear")
async def clear_canvas_admin(request: Request,
                             x_admin_token: str | None = Header(default=None)):
    expected_token = os.getenv("ADMIN_TOKEN")
    if not expected_token or not secrets.compare_digest(x_admin_token or "", expected_token):
        raise HTTPException(status_code=403, detail="admin token required")
    operation_id = request.headers.get("X-Operation-ID") or str(uuid.uuid4())
    result = await perform_clear(operation_id, "admin-global-clear", clear_all=True)
    return {**result, "scope": "all"}


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    token = websocket.cookies.get(SESSION_COOKIE)
    if not known_session(token):
        await websocket.close(code=1008, reason="Open the canvas to create a session")
        return

    try:
        await websocket.accept()
        # Register and snapshot under the same lock as mutations+broadcasts.
        # A mutation is therefore either included in this snapshot or delivered
        # after it as a WebSocket event, never lost between the two.
        async with canvas_lock:
            try:
                state = await load_canvas_snapshot()
                pixels.clear()
                pixels.update(state["cache"])
            except (ShardRequestError, ValueError):
                await websocket.close(code=1011, reason="Canvas storage is unavailable")
                return
            _, websocket_user_id = session_for(token)
            manager.connect(websocket, websocket_user_id)
            await asyncio.wait_for(websocket.send_json({"type": "state", "pixels": state["pixels"],
                                                        "positions": state["positions"],
                                                        "undo_available": undo_history_count(websocket_user_id)}), timeout=2.0)
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    except Exception:
        # Failed sends and other connection errors must not leak stale sockets.
        logger.exception("WebSocket session ended unexpectedly")
    finally:
        manager.disconnect(websocket)
