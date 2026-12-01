import asyncio
import threading

import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request as StarletteRequest

from frontend import main as coordinator
from shard.main import create_app
from shared.tiles import tile_for_pixel


def test_draw_during_snapshot_copy_is_caught_up_before_cutover(tmp_path, monkeypatch):
    monkeypatch.setattr(coordinator, "OWNERSHIP_DB_PATH", tmp_path / "ownership.sqlite3")
    source = TestClient(create_app("shard-1", 8001, tmp_path / "one.sqlite3"))
    destination = TestClient(create_app("shard-2", 8002, tmp_path / "two.sqlite3"))
    third = TestClient(create_app("shard-3", 8003, tmp_path / "three.sqlite3"))
    tile = tile_for_pixel(0, 0)
    token, _ = coordinator.session_for(None)
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": "/draw", "raw_path": b"/draw",
        "query_string": b"", "headers": [(b"cookie", f"{coordinator.SESSION_COOKIE}={token}".encode())],
        "server": ("testserver", 80), "client": ("testclient", 123),
    }
    copied_while_drawing = False

    async def request(shard_id, method, path, *, params=None, body=None):
        nonlocal copied_while_drawing
        client = {"shard-1": source, "shard-2": destination, "shard-3": third}[shard_id]
        response = client.request(method, path, params=params, json=body)
        if response.status_code >= 400:
            raise coordinator.ShardRequestError(shard_id, response.text, response.status_code)
        if shard_id == "shard-2" and path.endswith("/install") and not copied_while_drawing:
            copied_while_drawing = True
            result = await coordinator.draw(
                coordinator.DrawRequest(x=0, y=0, color="#0000ff", operation_id="during-copy"),
                StarletteRequest(scope),
            )
            assert result.status_code == 200
        return response.json()

    monkeypatch.setattr(coordinator, "request_shard", request)
    with source, destination, third:
        first = {"x": 0, "y": 0, "tile_id": tile.tile_id, "color": "#ff0000",
                 "owner": "alice", "epoch": 1, "operation_id": "before-copy"}
        assert source.post("/pixels", json=first).status_code == 201
        result = asyncio.run(coordinator.transfer_tile(tile, "shard-2"))
        assert copied_while_drawing
        assert result["epoch"] == 2
        snapshot = destination.get(f"/tiles/{tile.tile_id}/snapshot").json()
        assert snapshot["last_sequence"] == 2
        assert snapshot["pixels"][0]["color"] == "#0000FF"
        assert source.post("/pixels", json={**first, "operation_id": "stale"}).status_code == 409


def test_registered_shard_can_receive_tile_without_remapping_other_owners(tmp_path, monkeypatch):
    monkeypatch.setattr(coordinator, "OWNERSHIP_DB_PATH", tmp_path / "ownership.sqlite3")
    monkeypatch.setenv("ADMIN_TOKEN", "migration-registration-token")
    monkeypatch.setenv("SHARD_IDS", "shard-1,shard-2,shard-3")
    monkeypatch.setenv(
        "SHARD_URLS",
        "shard-1=http://shard-1:8001,shard-2=http://shard-2:8002,shard-3=http://shard-3:8003",
    )
    clients = {
        "shard-1": TestClient(create_app("shard-1", 8001, tmp_path / "one.sqlite3")),
        "shard-2": TestClient(create_app("shard-2", 8002, tmp_path / "two.sqlite3")),
        "shard-3": TestClient(create_app("shard-3", 8003, tmp_path / "three.sqlite3")),
        "shard-4": TestClient(create_app("shard-4", 8004, tmp_path / "four.sqlite3")),
    }
    for shard_client in clients.values():
        shard_client.__enter__()
    tile = tile_for_pixel(0, 0)
    unrelated = tile_for_pixel(25, 0)
    expected_unrelated_owner = coordinator.ownership_for_tile(unrelated)

    async def verify_shard_identity(shard_id, base_url):
        assert (shard_id, base_url) == ("shard-4", "http://shard-4:8004")

    async def request(shard_id, method, path, *, params=None, body=None):
        response = clients[shard_id].request(method, path, params=params, json=body)
        if response.status_code >= 400:
            raise coordinator.ShardRequestError(shard_id, response.text, response.status_code)
        return response.json()

    monkeypatch.setattr(coordinator, "verify_shard_identity", verify_shard_identity)
    monkeypatch.setattr(coordinator, "request_shard", request)
    try:
        registration = asyncio.run(coordinator.register_shard(
            coordinator.ShardRegistrationRequest(shard_id="shard-4", base_url="http://shard-4:8004"),
            x_admin_token="migration-registration-token",
        ))
        assert registration["membership"] == "registered"
        initial = {"x": 0, "y": 0, "tile_id": tile.tile_id, "color": "#abcdef",
                   "owner": "alice", "epoch": 1, "operation_id": "registered-destination-op"}
        assert clients["shard-1"].post("/pixels", json=initial).status_code == 201

        result = asyncio.run(coordinator.transfer_tile(tile, "shard-4"))
        assert result == {"tile_id": tile.tile_id, "owner": "shard-4", "epoch": 2}
        assert coordinator.ownership_for_tile(tile) == ("shard-4", 2)
        assert coordinator.ownership_for_tile(unrelated) == expected_unrelated_owner
        imported = clients["shard-4"].get(f"/tiles/{tile.tile_id}/snapshot").json()
        assert imported["epoch"] == 2
        assert imported["last_sequence"] == 1
        assert imported["pixels"][0]["color"] == "#ABCDEF"

        state = asyncio.run(coordinator.load_canvas_snapshot())
        assert state["pixels"] == {"0,0": "#ABCDEF"}
    finally:
        for shard_client in clients.values():
            shard_client.__exit__(None, None, None)


def test_replay_tile_history_applies_draw_clear_undo_and_rejects_duplicate_ids():
    tile_id = "tile-00-00"
    operations = [
        {"operation_id": "draw-a", "epoch": 1, "sequence": 1,
         "payload": [0, 0, tile_id, "#ff0000", "alice"]},
        {"operation_id": "clear-a", "epoch": 1, "sequence": 2,
         "payload": {"kind": "clear", "user_id": "alice", "coordinates": [{"x": 0, "y": 0}]}},
        {"operation_id": "undo-clear", "epoch": 1, "sequence": 3,
         "payload": {"kind": "undo_clear", "user_id": "alice", "restored_pixels": [
             {"x": 0, "y": 0, "color": "#FF0000", "owner": "alice"}]}},
        {"operation_id": "undo-draw", "epoch": 2, "sequence": 4,
         "payload": {"kind": "undo", "outcome": "undone", "user_id": "alice", "x": 0, "y": 0,
                     "expected_color": "#FF0000", "previous_pixel": None}},
    ]
    assert coordinator.replay_tile_history(tile_id, operations, 4) == {}
    assert coordinator.replay_tile_history(tile_id, operations, 3)["0,0"]["color"] == "#FF0000"
    # A durable snapshot at sequence 3 is a valid replay baseline for the suffix.
    baseline = [{"x": 0, "y": 0, "color": "#ff0000", "owner": "alice"}]
    assert coordinator.replay_tile_history(tile_id, [operations[-1]], 4, baseline, 3, 1, 2) == {}
    with pytest.raises(ValueError, match="invalid replay history"):
        coordinator.replay_tile_history(tile_id, [operations[-1]], 4, baseline, 2, 1, 2)
    duplicate = [*operations, {**operations[-1], "sequence": 5}]
    with pytest.raises(ValueError, match="duplicate"):
        coordinator.replay_tile_history(tile_id, duplicate, 5)


def test_replay_verification_is_read_only_and_fails_closed_for_missing_shard(tmp_path, monkeypatch):
    monkeypatch.setattr(coordinator, "OWNERSHIP_DB_PATH", tmp_path / "ownership.sqlite3")
    monkeypatch.setenv("ADMIN_TOKEN", "replay-token")
    monkeypatch.setenv("SHARD_IDS", "shard-1")
    monkeypatch.setenv("SHARD_URLS", "shard-1=http://shard-1:8001")
    shard = TestClient(create_app("shard-1", 8001, tmp_path / "one.sqlite3"))
    shard.__enter__()
    tile = tile_for_pixel(0, 0)
    draw = {"x": 0, "y": 0, "tile_id": tile.tile_id, "color": "#abcdef", "owner": "alice",
            "epoch": 1, "operation_id": "replay-draw"}

    async def request(shard_id, method, path, *, params=None, body=None):
        response = shard.request(method, path, params=params, json=body)
        if response.status_code >= 400:
            raise coordinator.ShardRequestError(shard_id, response.text, response.status_code)
        return response.json()

    monkeypatch.setattr(coordinator, "request_shard", request)
    try:
        assert shard.post("/pixels", json=draw).status_code == 201
        created_baseline = shard.post(f"/tiles/{tile.tile_id}/snapshots")
        assert created_baseline.status_code == 200
        second_draw = {**draw, "x": 1, "color": "#123456", "operation_id": "replay-draw-after-snapshot"}
        assert shard.post("/pixels", json=second_draw).status_code == 201
        expected = coordinator.canonical_canvas_hash({"0,0": "#ABCDEF", "1,0": "#123456"})
        ownership_before = coordinator.ownership_for_tile_readonly(tile)
        with TestClient(coordinator.app) as client:
            assert client.post("/admin/replay/verify", json={"expected_hash": expected}).status_code == 403
            invalid = client.post("/admin/replay/verify", headers={"X-Admin-Token": "replay-token"},
                                  json={"expected_hash": "not-a-hash"})
            assert invalid.status_code == 422
            bad_tile_cut = client.post(
                "/admin/replay/verify", headers={"X-Admin-Token": "replay-token"},
                json={"expected_hash": expected,
                      "checkpoint": {"tile-not-real": {"epoch": 1, "sequence": 2}}},
            )
            assert bad_tile_cut.status_code == 409
            bad_sequence_cut = client.post(
                "/admin/replay/verify", headers={"X-Admin-Token": "replay-token"},
                json={"expected_hash": expected,
                      "checkpoint": {tile.tile_id: {"epoch": 1, "sequence": True}}},
            )
            assert bad_sequence_cut.status_code == 409
            response = client.post("/admin/replay/verify", headers={"X-Admin-Token": "replay-token"},
                                   json={"expected_hash": expected})
            assert response.status_code == 200
            assert response.json()["matches"] is True
            before = shard.get(f"/tiles/{tile.tile_id}/snapshot").json()
            operations_before = shard.get(f"/tiles/{tile.tile_id}/operations").json()
            snapshots_before = shard.get(f"/tiles/{tile.tile_id}/snapshots").json()
            mismatch = client.post("/admin/replay/verify", headers={"X-Admin-Token": "replay-token"},
                                   json={"expected_hash": "0" * 64})
            assert mismatch.status_code == 200 and mismatch.json()["matches"] is False
            assert mismatch.json()["tile_context"] == [{"tile_id": tile.tile_id, "owner": "shard-1",
                                                          "epoch": 1, "sequence": 2}]
            assert shard.get(f"/tiles/{tile.tile_id}/snapshot").json() == before
            assert shard.get(f"/tiles/{tile.tile_id}/operations").json() == operations_before
            assert shard.get(f"/tiles/{tile.tile_id}/snapshots").json() == snapshots_before
            assert coordinator.ownership_for_tile_readonly(tile) == ownership_before

        # Both the operation log and coordinator ownership survive service restarts.
        shard.__exit__(None, None, None)
        shard = TestClient(create_app("shard-1", 8001, tmp_path / "one.sqlite3"))
        shard.__enter__()
        with TestClient(coordinator.app) as client:
            restarted = client.post("/admin/replay/verify", headers={"X-Admin-Token": "replay-token"},
                                    json={"expected_hash": expected})
            assert restarted.status_code == 200 and restarted.json()["matches"] is True

        async def unavailable(*_args, **_kwargs):
            raise coordinator.ShardRequestError("shard-1", "owner shard is unavailable")

        monkeypatch.setattr(coordinator, "request_shard", unavailable)
        with TestClient(coordinator.app) as client:
            assert client.post("/admin/replay/verify", headers={"X-Admin-Token": "replay-token"},
                               json={"expected_hash": expected}).status_code == 503
    finally:
        shard.__exit__(None, None, None)


def test_fence_recovery_and_return_transfer(tmp_path, monkeypatch):
    monkeypatch.setattr(coordinator, "OWNERSHIP_DB_PATH", tmp_path / "ownership.sqlite3")
    source = TestClient(create_app("shard-1", 8001, tmp_path / "one.sqlite3"))
    destination = TestClient(create_app("shard-2", 8002, tmp_path / "two.sqlite3"))
    tile = tile_for_pixel(0, 0)
    payload = {"x": 0, "y": 0, "tile_id": tile.tile_id, "color": "#ff0000",
               "owner": "alice", "epoch": 1, "operation_id": "first"}

    with source, destination:
        assert source.post("/pixels", json=payload).status_code == 201
        failed_once = False
        activation_failed_once = False

        async def request(shard_id, method, path, *, params=None, body=None):
            nonlocal failed_once, activation_failed_once
            if shard_id == "shard-2" and path.endswith("/install") and not failed_once:
                failed_once = True
                raise coordinator.ShardRequestError(shard_id, "simulated destination failure")
            client = {"shard-1": source, "shard-2": destination}[shard_id]
            response = client.request(method, path, params=params, json=body)
            if response.status_code >= 400:
                raise coordinator.ShardRequestError(shard_id, response.text, response.status_code)
            if shard_id == "shard-2" and path.endswith("/activate") and not activation_failed_once:
                activation_failed_once = True
                raise coordinator.ShardRequestError(shard_id, "simulated lost activation response")
            return response.json()

        monkeypatch.setattr(coordinator, "request_shard", request)
        with pytest.raises(coordinator.ShardRequestError):
            asyncio.run(coordinator.transfer_tile(tile, "shard-2"))
        assert coordinator.pending_transfer(tile.tile_id) is not None
        # The source keeps accepting writes while the destination is down.
        assert source.post("/pixels", json={**payload, "operation_id": "late"}).status_code == 201

        with pytest.raises(coordinator.ShardRequestError):
            asyncio.run(coordinator.transfer_tile(tile, "shard-2"))
        assert coordinator.pending_transfer(tile.tile_id) is not None
        assert asyncio.run(coordinator.recover_pending_transfers_once()) == 1
        assert coordinator.pending_transfer(tile.tile_id) is None
        assert coordinator.ownership_for_tile(tile) == ("shard-2", 2)
        assert asyncio.run(coordinator.transfer_tile(tile, "shard-2"))["epoch"] == 2
        assert destination.get(f"/tiles/{tile.tile_id}/snapshot").json()["pixels"][0]["color"] == "#FF0000"
        assert destination.get(f"/tiles/{tile.tile_id}/operations").json()["operations"][0]["operation_id"] == "first"
        assert destination.post("/pixels", json={**payload, "epoch": 1, "operation_id": "stale"}).status_code == 409
        assert destination.post("/pixels", json={**payload, "epoch": 2, "operation_id": "second"}).json()["sequence"] == 3

        back = asyncio.run(coordinator.transfer_tile(tile, "shard-1"))
        assert back["epoch"] == 3
        assert source.get(f"/tiles/{tile.tile_id}/snapshot").json()["last_sequence"] == 3
        assert [op["operation_id"] for op in source.get(f"/tiles/{tile.tile_id}/operations").json()["operations"]] == ["first", "late", "second"]


def test_coordinator_starts_transfer_recovery_task(tmp_path, monkeypatch):
    monkeypatch.setattr(coordinator, "OWNERSHIP_DB_PATH", tmp_path / "ownership.sqlite3")
    called = threading.Event()

    async def recover_once():
        called.set()
        return 0

    monkeypatch.setattr(coordinator, "recover_pending_transfers_once", recover_once)
    with TestClient(coordinator.app):
        assert called.wait(timeout=2)


def test_pending_transfer_stays_fenced_until_destination_recovers(tmp_path, monkeypatch):
    monkeypatch.setattr(coordinator, "OWNERSHIP_DB_PATH", tmp_path / "ownership.sqlite3")
    source = TestClient(create_app("shard-1", 8001, tmp_path / "one.sqlite3"))
    destination = TestClient(create_app("shard-2", 8002, tmp_path / "two.sqlite3"))
    tile = tile_for_pixel(0, 0)
    unavailable = True

    async def request(shard_id, method, path, *, params=None, body=None):
        if shard_id == "shard-2" and unavailable:
            raise coordinator.ShardRequestError(shard_id, "destination down")
        client = {"shard-1": source, "shard-2": destination}[shard_id]
        response = client.request(method, path, params=params, json=body)
        if response.status_code >= 400:
            raise coordinator.ShardRequestError(shard_id, response.text, response.status_code)
        return response.json()

    monkeypatch.setattr(coordinator, "request_shard", request)
    with source, destination:
        with pytest.raises(coordinator.ShardRequestError):
            asyncio.run(coordinator.transfer_tile(tile, "shard-2"))
        assert asyncio.run(coordinator.recover_pending_transfers_once()) == 0
        assert coordinator.pending_transfer(tile.tile_id) is not None
        assert source.post("/pixels", json={"x": 0, "y": 0, "tile_id": tile.tile_id,
                                            "color": "#ff0000", "owner": "alice", "epoch": 1,
                                            "operation_id": "late"}).status_code == 201
        unavailable = False
        assert asyncio.run(coordinator.recover_pending_transfers_once()) == 1
        assert coordinator.ownership_for_tile(tile) == ("shard-2", 2)
        assert coordinator.pending_transfer(tile.tile_id) is None
        assert destination.get(f"/tiles/{tile.tile_id}/snapshot").json()["last_sequence"] == 1


@pytest.mark.parametrize("failure_point", ["snapshot", "operations", "import-operations", "fence", "activate"])
def test_lost_response_at_each_transfer_phase_recovers(tmp_path, monkeypatch, failure_point):
    monkeypatch.setattr(coordinator, "OWNERSHIP_DB_PATH", tmp_path / "ownership.sqlite3")
    source = TestClient(create_app("shard-1", 8001, tmp_path / "one.sqlite3"))
    destination = TestClient(create_app("shard-2", 8002, tmp_path / "two.sqlite3"))
    tile = tile_for_pixel(0, 0)
    failed = False

    async def request(shard_id, method, path, *, params=None, body=None):
        nonlocal failed
        client = {"shard-1": source, "shard-2": destination}[shard_id]
        response = client.request(method, path, params=params, json=body)
        if response.status_code >= 400:
            raise coordinator.ShardRequestError(shard_id, response.text, response.status_code)
        if path.endswith("/" + failure_point) and not failed:
            failed = True
            raise coordinator.ShardRequestError(shard_id, "simulated lost response")
        return response.json()

    monkeypatch.setattr(coordinator, "request_shard", request)
    with source, destination:
        write = {"x": 0, "y": 0, "tile_id": tile.tile_id, "color": "#ff0000",
                 "owner": "alice", "epoch": 1, "operation_id": "original"}
        assert source.post("/pixels", json=write).status_code == 201
        with pytest.raises(coordinator.ShardRequestError):
            asyncio.run(coordinator.transfer_tile(tile, "shard-2"))
        assert failed
        assert coordinator.pending_transfer(tile.tile_id) is not None
        assert asyncio.run(coordinator.recover_pending_transfers_once()) == 1
        assert coordinator.ownership_for_tile(tile) == ("shard-2", 2)
        assert destination.get(f"/tiles/{tile.tile_id}/snapshot").json()["pixels"][0]["color"] == "#FF0000"
        assert destination.post("/pixels", json={**write, "epoch": 2}).json()["duplicate"] is True
