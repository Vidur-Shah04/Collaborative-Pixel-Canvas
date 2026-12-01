import asyncio
from contextlib import ExitStack

import pytest
from fastapi.testclient import TestClient

from frontend import main as coordinator
from shard.main import create_app


ADMIN_HEADERS = {"X-Admin-Token": "checkpoint-test-token"}


@pytest.fixture
def checkpoint_cluster(tmp_path, monkeypatch):
    shard_ids = ("shard-1", "shard-2", "shard-3")
    monkeypatch.setattr(coordinator, "OWNERSHIP_DB_PATH", tmp_path / "ownership.sqlite3")
    monkeypatch.setenv("ADMIN_TOKEN", ADMIN_HEADERS["X-Admin-Token"])
    monkeypatch.setenv("SHARD_IDS", ",".join(shard_ids))
    monkeypatch.setenv(
        "SHARD_URLS",
        ",".join(f"{shard_id}=http://{shard_id}:{8001 + index}"
                 for index, shard_id in enumerate(shard_ids)),
    )
    monkeypatch.setattr(coordinator, "canvas_lock", asyncio.Lock())
    coordinator.pixels.clear()
    coordinator.sessions.clear()
    coordinator.manager.active_connections.clear()
    coordinator.manager.connection_users.clear()

    with ExitStack() as stack:
        shards = {
            shard_id: stack.enter_context(TestClient(create_app(
                shard_id, 8001 + index, tmp_path / f"{shard_id}.sqlite3"
            )))
            for index, shard_id in enumerate(shard_ids)
        }

        async def route_shard(shard_id, method, path, *, params=None, body=None):
            response = shards[shard_id].request(
                method, path, params=params, json=body,
            )
            if response.status_code >= 400:
                raise coordinator.ShardRequestError(
                    shard_id, response.text, response.status_code,
                )
            return response.json()

        monkeypatch.setattr(coordinator, "request_shard", route_shard)
        with TestClient(coordinator.app) as client:
            client.get("/")
            yield client, shards


def draw(client, x, color, operation_id):
    response = client.post("/draw", json={
        "x": x, "y": 0, "color": color, "operation_id": operation_id,
    })
    assert response.status_code == 200, response.text
    return response.json()


def test_checkpoint_restore_replays_global_suffix_and_is_idempotent(checkpoint_cluster):
    client, _ = checkpoint_cluster
    draw(client, 0, "#ff0000", "base-tile-0")
    draw(client, 25, "#0000ff", "base-tile-1")
    draw(client, 50, "#ffff00", "base-tile-2")

    created = client.post("/admin/checkpoints", headers=ADMIN_HEADERS,
                          json={"checkpoint_id": "multi-shard-baseline"})
    assert created.status_code == 200, created.text
    assert created.json()["status"] == "completed"
    assert created.json()["tile_count"] == 3
    assert created.json()["shard_count"] == 3

    manifest_response = client.get(
        "/admin/checkpoints/multi-shard-baseline", headers=ADMIN_HEADERS,
    )
    assert manifest_response.status_code == 200
    manifest = manifest_response.json()["manifest"]
    assert manifest["commit_position"] == 3
    assert {tile["shard_id"] for tile in manifest["tiles"]} == {
        "shard-1", "shard-2", "shard-3",
    }

    draw(client, 26, "#00ff00", "after-checkpoint-tile-1")
    draw(client, 1, "#ff00ff", "after-checkpoint-tile-0")
    draw(client, 0, "#123456", "overwrite-after-checkpoint")
    expected_hash = client.get("/hash").json()["hash"]
    state_before = client.get("/state").json()
    history_before = client.get(
        "/admin/history", headers=ADMIN_HEADERS,
    ).json()
    assert history_before["latest_position"] == 6
    assert [event["commit_position"] for event in history_before["events"]] == [
        1, 2, 3, 4, 5, 6,
    ]

    position_five = client.get(
        "/admin/checkpoints/multi-shard-baseline/frame?through_position=5",
        headers=ADMIN_HEADERS,
    )
    assert position_five.status_code == 200, position_five.text
    assert position_five.json()["through_position"] == 5
    assert position_five.json()["colors"] == {
        "0,0": "#FF0000",
        "25,0": "#0000FF",
        "50,0": "#FFFF00",
        "26,0": "#00FF00",
        "1,0": "#FF00FF",
    }

    restore_payload = {
        "checkpoint_id": "multi-shard-baseline",
        "expected_hash": expected_hash,
        "recovery_id": "restore-multi-shard-baseline",
    }
    restored = client.post(
        "/admin/checkpoints/restore", headers=ADMIN_HEADERS, json=restore_payload,
    )
    assert restored.status_code == 200, restored.text
    assert restored.json() == {
        "recovery_id": "restore-multi-shard-baseline",
        "checkpoint_id": "multi-shard-baseline",
        "status": "complete",
        "expected_hash": expected_hash,
    }
    assert client.get("/hash").json()["hash"] == expected_hash
    assert client.get("/state").json() == state_before

    repeated = client.post(
        "/admin/checkpoints/restore", headers=ADMIN_HEADERS, json=restore_payload,
    )
    assert repeated.status_code == 200, repeated.text
    assert repeated.json() == restored.json()
    assert client.get("/state").json() == state_before
    history_after = client.get("/admin/history", headers=ADMIN_HEADERS).json()
    assert history_after["latest_position"] == history_before["latest_position"]
    assert history_after["events"] == history_before["events"]

    verified = client.post(
        "/admin/history/verify", headers=ADMIN_HEADERS,
        json={"checkpoint_id": "multi-shard-baseline"},
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["matches_live"] is True
    assert verified.json()["replayed_hash"] == expected_hash


def test_checkpoint_restore_resumes_after_shard_unavailable(
    checkpoint_cluster, monkeypatch,
):
    client, _ = checkpoint_cluster
    draw(client, 0, "#ff0000", "restore-base-tile-0")
    draw(client, 25, "#0000ff", "restore-base-tile-1")
    created = client.post("/admin/checkpoints", headers=ADMIN_HEADERS,
                          json={"checkpoint_id": "restore-recovery-baseline"})
    assert created.status_code == 200, created.text

    draw(client, 0, "#00ff00", "restore-later-tile-0")
    draw(client, 25, "#ffff00", "restore-later-tile-1")
    expected_hash = client.get("/hash").json()["hash"]
    state_before = client.get("/state").json()
    history_before = client.get("/admin/history", headers=ADMIN_HEADERS).json()

    unavailable = {"shard-2": True}
    route_shard = coordinator.request_shard

    async def fail_one_shard(shard_id, method, path, *, params=None, body=None):
        if (unavailable.get(shard_id) and method == "POST"
                and path.endswith("/snapshots/coordinated")):
            raise coordinator.ShardRequestError(shard_id, "simulated shard outage", 503)
        return await route_shard(
            shard_id, method, path, params=params, body=body,
        )

    monkeypatch.setattr(coordinator, "request_shard", fail_one_shard)
    restore_payload = {
        "checkpoint_id": "restore-recovery-baseline",
        "expected_hash": expected_hash,
        "recovery_id": "resume-after-shard-outage",
    }
    failed = client.post(
        "/admin/checkpoints/restore", headers=ADMIN_HEADERS, json=restore_payload,
    )
    assert failed.status_code == 503
    assert failed.json()["detail"]["recovery_id"] == "resume-after-shard-outage"

    recovery = client.get(
        "/admin/checkpoint-recoveries/resume-after-shard-outage",
        headers=ADMIN_HEADERS,
    )
    assert recovery.status_code == 200
    assert recovery.json()["status"] == "restoring"

    unavailable["shard-2"] = False
    resumed = client.post(
        "/admin/checkpoints/restore", headers=ADMIN_HEADERS, json=restore_payload,
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["status"] == "complete"
    assert resumed.json()["expected_hash"] == expected_hash
    assert client.get("/hash").json()["hash"] == expected_hash
    assert client.get("/state").json() == state_before

    history_after = client.get("/admin/history", headers=ADMIN_HEADERS).json()
    assert history_after["latest_position"] == history_before["latest_position"]
    assert history_after["events"] == history_before["events"]
    positions = client.get("/state").json()["positions"]
    assert positions == {
        "tile-00-00": {"epoch": 1, "sequence": 2},
        "tile-00-01": {"epoch": 1, "sequence": 2},
    }
