import asyncio
import json
import sqlite3
import time
from contextlib import ExitStack

import pytest
from fastapi.testclient import TestClient

from frontend import main as coordinator
from shared.tiles import tile_for_pixel
from shard.main import create_app


def test_clear_undo_and_pending_migration_recover_idempotently(tmp_path, monkeypatch):
    database = tmp_path / "ownership.sqlite3"
    monkeypatch.setattr(coordinator, "OWNERSHIP_DB_PATH", database)
    monkeypatch.setenv("SHARD_IDS", "shard-1,shard-2,shard-3")
    monkeypatch.setenv(
        "SHARD_URLS",
        "shard-1=http://shard-1:8001,"
        "shard-2=http://shard-2:8002,"
        "shard-3=http://shard-3:8003",
    )
    monkeypatch.setattr(coordinator, "canvas_lock", asyncio.Lock())
    coordinator.pixels.clear()
    coordinator.sessions.clear()
    coordinator.manager.active_connections.clear()
    coordinator.manager.connection_users.clear()

    unavailable = {"destination": True}
    with ExitStack() as stack:
        shards = {
            shard_id: stack.enter_context(TestClient(create_app(
                shard_id, 8001 + index, tmp_path / f"{shard_id}.sqlite3",
            )))
            for index, shard_id in enumerate(("shard-1", "shard-2", "shard-3"))
        }

        async def route_shard(shard_id, method, path, *, params=None, body=None):
            if (unavailable["destination"] and shard_id == "shard-3"
                    and method == "POST" and path.endswith("/install")):
                raise coordinator.ShardRequestError(shard_id, "simulated destination outage", 503)
            response = shards[shard_id].request(
                method, path, params=params, json=body,
            )
            if response.status_code >= 400:
                raise coordinator.ShardRequestError(
                    shard_id, response.text, response.status_code,
                )
            return response.json()

        monkeypatch.setattr(coordinator, "request_shard", route_shard)
        moving_tile = tile_for_pixel(25, 0)
        with TestClient(coordinator.app) as client:
            client.get("/")
            for x, color, operation_id in (
                (0, "#ff0000", "seed-tile-0"),
                (25, "#0000ff", "seed-tile-1"),
            ):
                response = client.post("/draw", json={
                    "x": x, "y": 0, "color": color, "operation_id": operation_id,
                })
                assert response.status_code == 200, response.text

            cleared = client.delete(
                "/clear", headers={"X-Operation-ID": "migration-clear"},
            )
            assert cleared.status_code == 200, cleared.text

            with pytest.raises(coordinator.ShardRequestError):
                asyncio.run(coordinator.transfer_tile(moving_tile, "shard-3"))
            assert coordinator.pending_transfer(moving_tile.tile_id)["phase"] == "preparing"

            first_undo = client.post(
                "/undo", headers={"X-Operation-ID": "clear-undo-during-migration"},
            )
            assert first_undo.status_code == 503
            with sqlite3.connect(database) as connection:
                pending_global = connection.execute(
                    "SELECT operation_type,status FROM global_operations "
                    "WHERE operation_id='clear-undo-during-migration'"
                ).fetchone()
                pending_undo = connection.execute(
                    "SELECT status,action_type,action_payload FROM undo_attempts "
                    "WHERE attempt_id='clear-undo-during-migration'"
                ).fetchone()
            assert pending_global == ("undo", "pending")
            assert pending_undo[0:2] == ("pending", "clear")
            assert json.loads(pending_undo[2])["operation_id"] == "migration-clear"
            session_token = client.cookies[coordinator.SESSION_COOKIE]

        unavailable["destination"] = False
        with TestClient(coordinator.app) as restarted_client:
            restarted_client.cookies.set(coordinator.SESSION_COOKIE, session_token)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with sqlite3.connect(database) as connection:
                    transfer = connection.execute(
                        "SELECT 1 FROM transfers WHERE tile_id=?",
                        (moving_tile.tile_id,),
                    ).fetchone()
                    undo = connection.execute(
                        "SELECT status FROM undo_attempts "
                        "WHERE attempt_id='clear-undo-during-migration'"
                    ).fetchone()
                if transfer is None and undo == ("complete",):
                    break
                time.sleep(0.05)
            assert transfer is None
            assert undo == ("complete",)

            assert coordinator.ownership_for_tile(moving_tile) == ("shard-3", 2)
            assert asyncio.run(coordinator.recover_pending_undos_once()) == 0
            assert asyncio.run(coordinator.recover_pending_transfers_once()) == 0

            retry = restarted_client.post(
                "/undo", headers={"X-Operation-ID": "clear-undo-during-migration"},
            )
            assert retry.status_code == 200, retry.text
            assert retry.json()["status"] == "undone"
            repeated = restarted_client.post(
                "/undo", headers={"X-Operation-ID": "clear-undo-during-migration"},
            )
            assert repeated.status_code == 200
            assert repeated.json() == retry.json()

            state = restarted_client.get("/state").json()
            assert state["pixels"] == {"0,0": "#FF0000", "25,0": "#0000FF"}
            assert state["positions"] == {
                "tile-00-00": {"epoch": 1, "sequence": 3},
                "tile-00-01": {"epoch": 2, "sequence": 3},
            }
            assert restarted_client.get("/hash").json()["hash"] == coordinator.canonical_canvas_hash({
                "0,0": "#FF0000", "25,0": "#0000FF",
            })

            with sqlite3.connect(database) as connection:
                global_rows = connection.execute(
                    "SELECT operation_id,status,commit_position FROM global_operations "
                    "ORDER BY commit_position"
                ).fetchall()
                undo_row = connection.execute(
                    "SELECT status FROM undo_attempts "
                    "WHERE attempt_id='clear-undo-during-migration'"
                ).fetchone()
            assert undo_row == ("complete",)
            assert [row[2] for row in global_rows] == [1, 2, 3, 4]
            assert global_rows[-1] == ("clear-undo-during-migration", "committed", 4)
