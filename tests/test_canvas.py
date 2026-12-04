import asyncio
import json
import sqlite3
import time
import uuid
from contextlib import ExitStack

from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect
from starlette.requests import Request as StarletteRequest

from frontend import main
from shared.tiles import configured_shard_ids, shard_for_tile, tile_for_pixel
from shard.main import create_app as create_shard_app


@pytest.fixture(autouse=True)
def reset_memory_state(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "OWNERSHIP_DB_PATH", tmp_path / "ownership.sqlite3")
    monkeypatch.setattr(main, "SESSION_COOKIE_SECURE", False)
    main.pixels.clear()
    main.sessions.clear()
    main.manager.active_connections.clear()
    main.manager.connection_users.clear()
    main.canvas_lock = asyncio.Lock()
    shard_pixels = {shard_id: {} for shard_id in configured_shard_ids()}
    prepared_clears = {shard_id: {} for shard_id in configured_shard_ids()}
    tile_positions = {shard_id: {} for shard_id in configured_shard_ids()}
    draw_operations = {shard_id: {} for shard_id in configured_shard_ids()}
    undo_operations = {shard_id: {} for shard_id in configured_shard_ids()}
    tile_snapshots = {shard_id: {} for shard_id in configured_shard_ids()}

    async def fake_request_shard(shard_id, method, path, *, params=None, body=None):
        records = shard_pixels[shard_id]
        if path.startswith("/tiles/") and "/snapshots" in path:
            parts = path.strip("/").split("/")
            tile_id = parts[1]
            if method == "POST" and parts == ["tiles", tile_id, "snapshots"]:
                position = tile_positions[shard_id].setdefault(
                    tile_id, {"epoch": 1, "sequence": 0})
                snapshot_id = f"test-snapshot-{shard_id}-{tile_id}-{uuid.uuid4()}"
                saved_pixels = [dict(row) for row in records.values()
                                if row.get("tile_id") == tile_id]
                snapshot = {"snapshot_id": snapshot_id, "tile_id": tile_id,
                            "epoch": position["epoch"], "last_sequence": position["sequence"],
                            "pixels": saved_pixels}
                tile_snapshots[shard_id][snapshot_id] = snapshot
                return {**snapshot, "pixel_count": len(saved_pixels)}
            if method == "GET" and len(parts) == 3:
                return {"tile_id": tile_id, "snapshots": [
                    snapshot for snapshot in tile_snapshots[shard_id].values()
                    if snapshot["tile_id"] == tile_id
                ]}
            if method == "GET" and len(parts) == 4:
                snapshot = tile_snapshots[shard_id].get(parts[3])
                if snapshot is None:
                    raise AssertionError(f"Unknown fake snapshot {parts[3]}")
                return snapshot
        if path.startswith("/clear/"):
            operation_id, action = path.removeprefix("/clear/").split("/")
            if action == "prepare":
                previous = prepared_clears[shard_id].get(operation_id)
                clear_all = params.get("clear_all", False)
                coords = previous["coordinates"] if previous is not None else [
                    {"x": row["x"], "y": row["y"]} for row in records.values()
                    if clear_all or row["owner"] == params["user_id"]
                ]
                prior_pixels = previous["previous_pixels"] if previous is not None else [
                    dict(row) for row in records.values()
                    if clear_all or row["owner"] == params["user_id"]
                ]
                prepared_clears[shard_id][operation_id] = {"user_id": params["user_id"],
                    "clear_all": clear_all,
                    "coordinates": coords, "previous_pixels": prior_pixels}
                return {"status": "prepared", "operation_id": operation_id,
                        "coordinates": coords, "previous_pixels": prior_pixels}
            if action == "commit":
                prepared = prepared_clears[shard_id][operation_id]
                coords = prepared["coordinates"]
                for point in coords:
                    row = records.get((point["x"], point["y"]))
                    if row and (prepared["clear_all"] or row["owner"] == prepared["user_id"]):
                        records.pop((point["x"], point["y"]))
                return {"status": "committed", "operation_id": operation_id, "coordinates": coords}
            if action == "finalize":
                prepared = prepared_clears[shard_id][operation_id]
                if prepared.get("finalized"):
                    return {"status": "finalized", "operation_id": operation_id,
                            "positions": prepared["positions"]}
                positions = []
                tile_ids = sorted({tile_for_pixel(point["x"], point["y"]).tile_id
                                   for point in prepared["coordinates"]})
                for tile_id in tile_ids:
                    position = tile_positions[shard_id].setdefault(tile_id, {"epoch": 1, "sequence": 0})
                    position["sequence"] += 1
                    positions.append({"tile_id": tile_id, **position})
                prepared["finalized"] = True
                prepared["positions"] = positions
                return {"status": "finalized", "operation_id": operation_id, "positions": positions}
            raise AssertionError(f"Unexpected clear action: {action}")
        if path.startswith("/tiles/") and path.endswith("/undo-clear"):
            tile_id = path.split("/")[2]
            op_key = body["operation_id"] + ":" + tile_id
            if op_key in undo_operations[shard_id]:
                return {**undo_operations[shard_id][op_key], "duplicate": True}
            position = tile_positions[shard_id].setdefault(tile_id, {"epoch": body["epoch"], "sequence": 0})
            restored = []
            skipped = []
            for point in body["pixels"]:
                key = (point["x"], point["y"])
                if key in records:
                    skipped.append(point)
                else:
                    records[key] = {**point, "tile_id": tile_id}
                    restored.append(point)
            position["sequence"] += 1
            result = {"status": "restored", "operation_id": body["operation_id"] + ":" + tile_id,
                "clear_operation_id": body["clear_operation_id"], "tile_id": tile_id,
                "epoch": position["epoch"], "sequence": position["sequence"],
                "restored": len(restored), "skipped": len(skipped),
                "restored_pixels": restored, "skipped_pixels": skipped}
            undo_operations[shard_id][op_key] = result
            return result
        if path == "/tiles/positions":
            return {"shard_id": shard_id, "positions": [
                {"tile_id": tile_id, "epoch": value["epoch"], "last_sequence": value["sequence"]}
                for tile_id, value in tile_positions[shard_id].items()
            ]}
        if path == "/undo" and method == "POST":
            if body["operation_id"] in undo_operations[shard_id]:
                return {**undo_operations[shard_id][body["operation_id"]], "duplicate": True}
            key = (body["x"], body["y"])
            current = records.get(key)
            tile_id = body["tile_id"]
            position = tile_positions[shard_id].setdefault(tile_id, {"epoch": body["epoch"], "sequence": 0})
            status = "undone" if current and current["owner"] == body["owner"] and current["color"] == body["expected_color"] else "skipped"
            sequence = position["sequence"] + 1
            if status == "undone":
                if body["previous_pixel"] is None:
                    records.pop(key, None)
                else:
                    records[key] = {**body["previous_pixel"], "tile_id": tile_id}
            position["sequence"] = sequence
            result = {"status": status, "operation_id": body["operation_id"],
                      "tile_id": tile_id, "epoch": position["epoch"], "sequence": sequence,
                      "x": body["x"], "y": body["y"], "previous_pixel": body["previous_pixel"]}
            undo_operations[shard_id][body["operation_id"]] = result
            return result
        if path != "/pixels":
            raise AssertionError(f"Unexpected shard path: {path}")
        if method == "POST":
            tile = tile_for_pixel(body["x"], body["y"])
            assert body["tile_id"] == tile.tile_id
            assert shard_for_tile(tile) == shard_id
            if body["operation_id"] in draw_operations[shard_id]:
                return {**draw_operations[shard_id][body["operation_id"]], "duplicate": True}
            record = {
                "x": body["x"], "y": body["y"], "tile_id": tile.tile_id,
                "color": body["color"], "owner": body["owner"],
            }
            records[(record["x"], record["y"])] = record
            position = tile_positions[shard_id].setdefault(tile.tile_id, {"epoch": body["epoch"], "sequence": 0})
            position["sequence"] += 1
            result = {"status": "committed", "shard_id": shard_id, "epoch": position["epoch"],
                      "sequence": position["sequence"], **record}
            draw_operations[shard_id][body["operation_id"]] = result
            return result
        if method == "GET":
            return {"pixels": list(records.values())}
        if method == "DELETE":
            owner = params["user_id"]
            removed = [record for record in records.values() if record["owner"] == owner]
            for record in removed:
                records.pop((record["x"], record["y"]))
            return {"removed": [{"x": r["x"], "y": r["y"]} for r in removed]}
        raise AssertionError(f"Unexpected shard method: {method}")

    monkeypatch.setattr(main, "request_shard", fake_request_shard)
    yield


def test_different_sessions_draw_and_clear_only_their_current_pixels():
    alice = TestClient(main.app)
    bob = TestClient(main.app)

    assert alice.get("/").status_code == 200
    assert bob.get("/").status_code == 200
    alice.post("/draw", json={"x": 12, "y": 12, "color": "#ff0000"})
    bob.post("/draw", json={"x": 12, "y": 12, "color": "#00ff00"})
    alice.post("/draw", json={"x": 9, "y": 7, "color": "#0000ff"})

    result = alice.delete("/clear")

    assert result.json()["status"] == "ok"
    assert result.json()["cleared"] == 1
    assert result.json()["operation_id"]
    assert alice.get("/state").json()["pixels"] == {"12,12": "#00FF00"}
    assert bob.get("/state").json()["pixels"] == {"12,12": "#00FF00"}

    # The new owner may clear the overwritten pixel.
    result = bob.delete("/clear").json()
    assert result["status"] == "ok"
    assert result["cleared"] == 1
    assert alice.get("/state").json()["pixels"] == {}


def test_global_journal_replays_draw_clear_and_clear_undo():
    with TestClient(main.app) as client:
        client.get("/")
        draw = client.post("/draw", json={"x": 5, "y": 6, "color": "#ff0000",
                                          "operation_id": "journal-draw"})
        assert draw.status_code == 200
        cleared = client.delete("/clear", headers={"X-Operation-ID": "journal-clear"})
        assert cleared.status_code == 200
        undone = client.post("/undo", headers={"X-Operation-ID": "journal-undo-clear"})
        assert undone.status_code == 200
        assert client.get("/state").json()["pixels"] == {"5,6": "#FF0000"}

    with main.ownership_db() as connection:
        checkpoint = connection.execute(
            "SELECT manifest_json FROM coordinated_checkpoints WHERE status='completed' "
            "ORDER BY commit_position LIMIT 1"
        ).fetchone()
        events = [json.loads(row["event_json"]) for row in connection.execute(
            "SELECT event_json FROM global_operations WHERE status='committed' ORDER BY commit_position"
        ).fetchall()]
    replayed = main.replay_global_history(json.loads(checkpoint["manifest_json"]), events, 3)
    assert replayed == {"5,6": "#FF0000"}
    assert [event["commit_position"] for event in events] == [1, 2, 3]


def test_timelapse_frames_follow_global_commit_positions(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    client = TestClient(main.app)
    client.get("/")
    client.post("/draw", json={"x": 5, "y": 6, "color": "#ff0000",
                                "operation_id": "timelapse-draw"})
    client.delete("/clear", headers={"X-Operation-ID": "timelapse-clear"})
    client.post("/undo", headers={"X-Operation-ID": "timelapse-undo"})
    with main.ownership_db() as connection:
        checkpoint = connection.execute(
            "SELECT checkpoint_id FROM coordinated_checkpoints WHERE status='completed' "
            "ORDER BY commit_position LIMIT 1"
        ).fetchone()
    headers = {"X-Admin-Token": "test-admin"}
    after_draw = client.get(
        f"/admin/checkpoints/{checkpoint['checkpoint_id']}/frame?through_position=1", headers=headers
    )
    after_clear = client.get(
        f"/admin/checkpoints/{checkpoint['checkpoint_id']}/frame?through_position=2", headers=headers
    )
    after_undo = client.get(
        f"/admin/checkpoints/{checkpoint['checkpoint_id']}/frame?through_position=3", headers=headers
    )
    assert after_draw.status_code == after_clear.status_code == after_undo.status_code == 200
    assert after_draw.json()["colors"] == {"5,6": "#FF0000"}
    assert after_clear.json()["colors"] == {}
    assert after_undo.json()["colors"] == {"5,6": "#FF0000"}
    assert after_undo.json()["through_position"] == 3
    assert client.get(f"/admin/checkpoints/{checkpoint['checkpoint_id']}/frame").status_code == 403


def test_demo_pages_are_served_without_exposing_an_admin_token():
    client = TestClient(main.app)
    timelapse = client.get("/admin/timelapse")
    fault_demo = client.get("/admin/fault-demo")
    assert timelapse.status_code == fault_demo.status_code == 200
    assert "Global history player" in timelapse.text
    assert "Fault and recovery demo" in fault_demo.text
    assert "ADMIN_TOKEN" not in timelapse.text + fault_demo.text
    assert 'api("/admin/shards")' in fault_demo.text
    assert '"X-Admin-Token": token.value' in fault_demo.text
    assert 'id="clear-canvas"' in fault_demo.text
    assert 'api("/admin/clear"' in fault_demo.text


def test_coordinator_routes_each_draw_to_the_deterministic_tile_owner():
    client = TestClient(main.app)
    client.get("/")

    origin_tile = client.post("/draw", json={"x": 0, "y": 0, "color": "#ff0000"}).json()
    next_tile = client.post("/draw", json={"x": 25, "y": 0, "color": "#00ff00"}).json()

    assert (origin_tile["tile_id"], origin_tile["shard_id"]) == ("tile-00-00", "shard-1")
    assert (next_tile["tile_id"], next_tile["shard_id"]) == ("tile-00-01", "shard-2")


def test_unavailable_owner_shard_is_not_replaced_by_another_shard(monkeypatch):
    client = TestClient(main.app)
    client.get("/")
    selected_shards = []

    async def no_history_baseline():
        return None

    monkeypatch.setattr(main, "ensure_global_history_baseline", no_history_baseline)

    async def unavailable_owner(shard_id, method, path, *, params=None, body=None):
        selected_shards.append(shard_id)
        raise main.ShardRequestError(shard_id, "owner shard is unavailable")

    monkeypatch.setattr(main, "request_shard", unavailable_owner)
    response = client.post("/draw", json={"x": 25, "y": 0, "color": "#00ff00"})

    assert response.status_code == 503
    assert selected_shards == ["shard-2"]
    assert main.pixels == {}


def test_clear_removes_unoverwritten_pixels_and_repeated_clear_is_a_noop():
    client = TestClient(main.app)
    client.get("/")
    client.post("/draw", json={"x": 12, "y": 12, "color": "#ff0000"})
    client.post("/draw", json={"x": 13, "y": 12, "color": "#0000ff"})

    result = client.delete("/clear").json()
    assert result["status"] == "ok"
    assert result["cleared"] == 2
    assert result["operation_id"]
    assert client.get("/state").json()["pixels"] == {}
    result = client.delete("/clear").json()
    assert result["status"] == "ok"
    assert result["cleared"] == 0


def test_clear_only_removes_its_owner_when_users_have_distinct_pixels():
    alice = TestClient(main.app)
    bob = TestClient(main.app)
    alice.get("/")
    bob.get("/")
    alice.post("/draw", json={"x": 1, "y": 1, "color": "#ff0000"})
    alice.post("/draw", json={"x": 2, "y": 2, "color": "#ff0000"})
    bob.post("/draw", json={"x": 3, "y": 3, "color": "#00ff00"})

    assert alice.delete("/clear").json()["cleared"] == 2
    assert bob.get("/state").json()["pixels"] == {"3,3": "#00FF00"}
    assert bob.delete("/clear").json()["cleared"] == 1
    assert alice.get("/state").json()["pixels"] == {}


def test_draw_validates_canvas_coordinates_and_hex_color():
    client = TestClient(main.app)
    invalid_draws = [
        {"x": -1, "y": 0, "color": "#ffffff"},
        {"x": 1000, "y": 0, "color": "#ffffff"},
        {"x": 1.5, "y": 0, "color": "#ffffff"},
        {"x": True, "y": 0, "color": "#ffffff"},
        {"x": 0, "y": 0, "color": "red"},
        {"x": 0, "y": 0, "color": "#fffffff"},
    ]
    for payload in invalid_draws:
        assert client.post("/draw", json=payload).status_code == 422


def test_session_cookie_is_secure_for_local_http_and_survives_refresh():
    client = TestClient(main.app)
    first_page = client.get("/")
    cookie = first_page.cookies[main.SESSION_COOKIE]
    attributes = first_page.headers["set-cookie"].lower()

    assert "httponly" in attributes
    assert "samesite=lax" in attributes
    assert "secure" not in attributes  # Local HTTP development.
    user_id = main.sessions[cookie]

    refreshed_page = client.get("/")
    assert refreshed_page.cookies[main.SESSION_COOKIE] == cookie
    assert client.get("/state").status_code == 200
    assert main.sessions[cookie] == user_id


def test_two_browser_sessions_have_distinct_server_generated_ids():
    alice = TestClient(main.app)
    bob = TestClient(main.app)
    alice.get("/")
    bob.get("/")

    alice_id = main.sessions[alice.cookies[main.SESSION_COOKIE]]
    bob_id = main.sessions[bob.cookies[main.SESSION_COOKIE]]

    assert alice_id != bob_id
    assert alice_id != alice.cookies[main.SESSION_COOKIE]
    assert bob_id != bob.cookies[main.SESSION_COOKIE]

    # An extra client-supplied identity field cannot claim another session's pixels.
    alice.post("/draw", json={"x": 20, "y": 20, "color": "#ff0000", "user_id": bob_id})
    assert main.pixels["20,20"]["owner"] == alice_id


def test_session_cookie_is_secure_only_when_configured(monkeypatch):
    client = TestClient(main.app)

    monkeypatch.setattr(main, "SESSION_COOKIE_SECURE", False)
    local_cookie = client.get("/").headers["set-cookie"]
    assert "HttpOnly" in local_cookie
    assert "SameSite=lax" in local_cookie
    assert "Secure" not in local_cookie

    monkeypatch.setattr(main, "SESSION_COOKIE_SECURE", True)
    secure_cookie = client.get("/").headers["set-cookie"]
    assert "HttpOnly" in secure_cookie
    assert "SameSite=lax" in secure_cookie
    assert "Secure" in secure_cookie


def test_websocket_requires_a_server_registered_session():
    client = TestClient(main.app)
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws"):
            pass


def test_websocket_snapshot_and_broadcast_order_across_clear_and_draw():
    client = TestClient(main.app)
    client.get("/")
    client.post("/draw", json={"x": 1, "y": 2, "color": "#123456"})

    with client.websocket_connect("/ws") as socket:
        initial = socket.receive_json()
        assert initial["type"] == "state"
        assert initial["undo_available"] == 1
        assert initial["pixels"] == {"1,2": "#123456"}
        assert initial["positions"]["tile-00-00"] == {"epoch": 1, "sequence": 1}
        client.delete("/clear")
        client.post("/draw", json={"x": 3, "y": 4, "color": "#abcdef"})

        clear = socket.receive_json()
        assert clear["type"] == "clear" and clear["pixels"] == [[1, 2]]
        assert clear["positions"] == [{"tile_id": "tile-00-00", "epoch": 1, "sequence": 2}]
        assert socket.receive_json() == {"type": "undo_state", "available": 2, "limit": 10}
        draw = socket.receive_json()
        assert draw == {"type": "draw", "x": 3, "y": 4, "color": "#ABCDEF",
                        "tile_id": "tile-00-00", "epoch": 1, "sequence": 3}
        assert socket.receive_json() == {"type": "undo_state", "available": 3, "limit": 10}


def test_disconnected_websocket_is_removed_from_connection_manager():
    client = TestClient(main.app)
    client.get("/")
    with client.websocket_connect("/ws") as socket:
        assert socket.receive_json()["type"] == "state"
        assert len(main.manager.active_connections) == 1

    assert main.manager.active_connections == []


def test_draw_waits_until_websocket_initial_snapshot_is_sent():
    async def scenario():
        token, user_id = main.session_for(None)
        state_started = asyncio.Event()
        allow_state_send = asyncio.Event()
        allow_disconnect = asyncio.Event()

        class PausingWebSocket:
            cookies = {main.SESSION_COOKIE: token}
            messages = []

            async def accept(self):
                pass

            async def send_json(self, message):
                if message["type"] == "state":
                    state_started.set()
                    await allow_state_send.wait()
                self.messages.append(message)

            async def receive_text(self):
                await allow_disconnect.wait()
                raise WebSocketDisconnect()

        websocket = PausingWebSocket()
        socket_task = asyncio.create_task(main.websocket_endpoint(websocket))
        await state_started.wait()

        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "POST", "scheme": "http", "path": "/draw", "raw_path": b"/draw",
            "query_string": b"", "headers": [(b"cookie", f"{main.SESSION_COOKIE}={token}".encode())],
            "server": ("testserver", 80), "client": ("testclient", 123),
        }
        draw_task = asyncio.create_task(
            main.draw(main.DrawRequest(x=7, y=8, color="#abcdef"), StarletteRequest(scope))
        )
        await asyncio.sleep(0)
        assert not draw_task.done()

        allow_state_send.set()
        await draw_task
        allow_disconnect.set()
        await socket_task

        assert user_id == main.pixels["7,8"]["owner"]
        assert websocket.messages == [
            {"type": "state", "pixels": {}, "positions": {}, "undo_available": 0},
            {"type": "draw", "x": 7, "y": 8, "color": "#ABCDEF",
             "tile_id": "tile-00-00", "epoch": 1, "sequence": 1},
            {"type": "undo_state", "available": 1, "limit": 10},
        ]
        assert main.manager.active_connections == []

    asyncio.run(scenario())


def test_concurrent_clear_waits_for_inflight_draw_broadcast_and_leaves_consistent_state():
    async def scenario():
        token, user_id = main.session_for(None)
        draw_broadcast_started = asyncio.Event()
        allow_draw_broadcast = asyncio.Event()

        class PausingWebSocket:
            messages = []

            async def send_json(self, message):
                self.messages.append(message)
                if message["type"] == "draw":
                    draw_broadcast_started.set()
                    await allow_draw_broadcast.wait()

        websocket = PausingWebSocket()
        main.manager.active_connections.append(websocket)
        scope = {
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "method": "POST", "scheme": "http", "path": "/draw", "raw_path": b"/draw",
            "query_string": b"", "headers": [(b"cookie", f"{main.SESSION_COOKIE}={token}".encode())],
            "server": ("testserver", 80), "client": ("testclient", 123),
        }
        draw_task = asyncio.create_task(
            main.draw(main.DrawRequest(x=12, y=12, color="#ff0000"), StarletteRequest(scope))
        )
        await draw_broadcast_started.wait()
        assert main.pixels["12,12"] == {"color": "#FF0000", "owner": user_id}

        clear_scope = {**scope, "method": "DELETE", "path": "/clear", "raw_path": b"/clear"}
        clear_task = asyncio.create_task(main.clear_my_pixels(StarletteRequest(clear_scope)))
        await asyncio.sleep(0)
        assert not clear_task.done()

        allow_draw_broadcast.set()
        await draw_task
        clear_response = await clear_task

        clear_result = json.loads(clear_response.body)
        assert clear_result["status"] == "ok"
        assert clear_result["cleared"] == 1
        assert clear_result["operation_id"]
        assert main.pixels == {}
        assert [message["type"] for message in websocket.messages] == ["draw", "clear"]

    asyncio.run(scenario())


def test_websocket_receives_state_and_committed_draw_update():
    client = TestClient(main.app)
    client.get("/")
    with client.websocket_connect("/ws") as socket:
        first_state = socket.receive_json()
        assert first_state == {"type": "state", "pixels": {}, "positions": {}, "undo_available": 0}
        response = client.post("/draw", json={"x": 12, "y": 3, "color": "#abcdef"})
        assert response.status_code == 200
        assert socket.receive_json() == {
            "type": "draw", "x": 12, "y": 3, "color": "#ABCDEF",
            "tile_id": "tile-00-00", "epoch": 1, "sequence": 1,
        }


def test_canvas_hash_is_stable_for_pixel_order_and_color_case():
    first = {"25,0": "#abcdef", "0,0": "#123456"}
    reversed_order = {"0,0": "#123456", "25,0": "#ABCDEF"}
    assert main.canonical_canvas_hash(first) == main.canonical_canvas_hash(reversed_order)


def test_hash_endpoint_reports_canonical_sha256_for_authoritative_canvas():
    client = TestClient(main.app)
    client.get("/")
    client.post("/draw", json={"x": 25, "y": 0, "color": "#abcdef"})
    result = client.get("/hash").json()
    assert result == {
        "algorithm": "sha256",
        "serialization": "collaborative-pixel-canvas-v1; tile row-major, local y/x; uppercase #RRGGBB; colors only",
        "pixels": 1,
        "hash": main.canonical_canvas_hash({"25,0": "#ABCDEF"}),
    }


def test_admin_hash_verification_matches_and_rejects_mismatch(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    client = TestClient(main.app)
    client.get("/")
    client.post("/draw", json={"x": 25, "y": 0, "color": "#abcdef"})
    expected = main.canonical_canvas_hash({"25,0": "#ABCDEF"})
    matched = client.post("/admin/hash/verify", headers={"X-Admin-Token": "test-admin"},
                          json={"expected_hash": expected.upper()})
    assert matched.status_code == 200
    assert matched.json() == {"algorithm": "sha256", "expected_hash": expected,
                              "computed_hash": expected, "matches": True}
    mismatch = client.post("/admin/hash/verify", headers={"X-Admin-Token": "test-admin"},
                           json={"expected_hash": "0" * 64})
    assert mismatch.status_code == 200
    assert mismatch.json()["matches"] is False


def test_admin_hash_verification_rejects_invalid_hash_and_missing_auth(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    client = TestClient(main.app)
    assert client.post("/admin/hash/verify", json={"expected_hash": "bad"}).status_code == 403
    response = client.post("/admin/hash/verify", headers={"X-Admin-Token": "test-admin"},
                           json={"expected_hash": "bad"})
    assert response.status_code == 422


def test_admin_clear_canvas_requires_auth_and_clears_every_session(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    alice = TestClient(main.app)
    bob = TestClient(main.app)
    admin = TestClient(main.app)
    alice.get("/")
    bob.get("/")
    alice.post("/draw", json={"x": 1, "y": 2, "color": "#abcdef"})
    bob.post("/draw", json={"x": 26, "y": 2, "color": "#123456"})

    unauthorized = admin.post("/admin/clear")
    assert unauthorized.status_code == 403
    assert alice.get("/state").json()["pixels"] == {
        "1,2": "#ABCDEF",
        "26,2": "#123456",
    }

    headers = {"X-Admin-Token": "test-admin", "X-Operation-ID": "admin-clear-all"}
    with alice.websocket_connect("/ws") as socket:
        assert socket.receive_json()["type"] == "state"
        cleared = admin.post("/admin/clear", headers=headers)
        assert cleared.status_code == 200
        assert cleared.json()["scope"] == "all"
        assert cleared.json()["cleared"] == 2
        event = socket.receive_json()
        assert event["type"] == "clear"
        assert len(event["pixels"]) == 2

    assert alice.get("/state").json()["pixels"] == {}
    assert bob.get("/state").json()["pixels"] == {}
    history = admin.get("/admin/history", headers={"X-Admin-Token": "test-admin"}).json()
    clear_event = history["events"][-1]
    _, alice_id = main.session_for(alice.cookies[main.SESSION_COOKIE])
    _, bob_id = main.session_for(bob.cookies[main.SESSION_COOKIE])
    assert clear_event["operation_type"] == "clear"
    assert {change["before"]["owner"] for change in clear_event["changes"]} == {
        alice_id,
        bob_id,
    }
    alice.post("/draw", json={"x": 3, "y": 4, "color": "#fedcba"})
    retry = admin.post("/admin/clear", headers=headers)
    assert retry.status_code == 200
    assert alice.get("/state").json()["pixels"] == {"3,4": "#FEDCBA"}


def test_tile_history_replay_applies_admin_clear_to_all_owners():
    tile_id = tile_for_pixel(1, 2).tile_id
    result = main.replay_tile_history(
        tile_id,
        [{
            "operation_id": "clear:admin-clear:tile",
            "epoch": 1,
            "sequence": 2,
            "payload": {
                "kind": "clear",
                "clear_operation_id": "admin-clear",
                "user_id": "admin-global-clear",
                "clear_all": True,
                "coordinates": [{"x": 1, "y": 2}],
            },
        }],
        through_sequence=2,
        baseline=[{"x": 1, "y": 2, "color": "#abcdef", "owner": "another-session"}],
        baseline_sequence=1,
    )
    assert result == {}


def test_admin_hash_verification_fails_closed_and_does_not_mutate_history(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "test-admin")
    client = TestClient(main.app)
    client.get("/")
    client.post("/draw", json={"x": 1, "y": 1, "color": "#abcdef"})
    before_pixels = dict(main.pixels)
    with main.ownership_db() as connection:
        before_history = connection.execute("SELECT operation_id, sequence FROM user_draw_actions ORDER BY operation_id").fetchall()
    original = main.request_shard

    async def unavailable(shard_id, method, path, **kwargs):
        if shard_id == main.configured_shards()[0][0]:
            raise main.ShardRequestError(shard_id, "unavailable")
        return await original(shard_id, method, path, **kwargs)

    monkeypatch.setattr(main, "request_shard", unavailable)
    response = client.post("/admin/hash/verify", headers={"X-Admin-Token": "test-admin"},
                           json={"expected_hash": "0" * 64})
    assert response.status_code == 503
    assert main.pixels == before_pixels
    with main.ownership_db() as connection:
        after_history = connection.execute("SELECT operation_id, sequence FROM user_draw_actions ORDER BY operation_id").fetchall()
    assert [tuple(row) for row in after_history] == [tuple(row) for row in before_history]


def test_undo_skips_pixel_overwritten_by_another_user():
    alice = TestClient(main.app)
    bob = TestClient(main.app)
    alice.get("/")
    bob.get("/")
    alice.post("/draw", json={"x": 4, "y": 4, "color": "#ff0000"})
    bob.post("/draw", json={"x": 4, "y": 4, "color": "#0000ff"})
    result = alice.post("/undo", headers={"X-Operation-ID": "alice-undo-1"})
    assert result.status_code == 200
    assert result.json()["status"] == "skipped"
    assert main.pixels["4,4"]["owner"] == main.sessions[bob.cookies[main.SESSION_COOKIE]]


def test_undo_restores_prior_owner_when_current_user_undoes_overwrite():
    alice = TestClient(main.app)
    bob = TestClient(main.app)
    alice.get("/")
    bob.get("/")
    alice.post("/draw", json={"x": 7, "y": 8, "color": "#ff0000"})
    bob.post("/draw", json={"x": 7, "y": 8, "color": "#0000ff"})
    result = bob.post("/undo", headers={"X-Operation-ID": "bob-undo-1"})
    assert result.status_code == 200
    assert result.json()["status"] == "undone"
    assert main.pixels["7,8"]["color"] == "#FF0000"
    assert main.pixels["7,8"]["owner"] == main.sessions[alice.cookies[main.SESSION_COOKIE]]


def test_empty_undo_does_not_consume_a_lifetime_allowance():
    client = TestClient(main.app)
    client.get("/")
    for number in range(1, 13):
        result = client.post("/undo", headers={"X-Operation-ID": f"empty-undo-{number}"})
        assert result.status_code == 200
        assert result.json()["status"] == "nothing_to_undo"
    assert client.get("/undo/state").json() == {"available": 0, "limit": 10}


def test_rolling_undo_stack_evicts_only_oldest_eligible_action():
    client = TestClient(main.app)
    client.get("/")
    for x in range(11):
        assert client.post("/draw", json={"x": x, "y": 20, "color": "#ff0000"}).status_code == 200
    assert client.get("/undo/state").json() == {"available": 10, "limit": 10}
    first = client.post("/undo", headers={"X-Operation-ID": "rolling-undo-oldest"}).json()
    assert first["status"] == "undone"
    assert main.pixels["0,20"]["color"] == "#FF0000"  # first action was evicted
    assert "10,20" not in main.pixels  # newest action was undone


def test_undo_consumption_then_new_draw_keeps_rolling_history_bounded():
    client = TestClient(main.app)
    client.get("/")
    for x in range(10):
        client.post("/draw", json={"x": x, "y": 21, "color": "#ff0000"})
    for number in range(5):
        assert client.post("/undo", headers={"X-Operation-ID": f"consume-{number}"}).json()["status"] == "undone"
    assert client.get("/undo/state").json()["available"] == 5
    for x in range(10, 14):
        client.post("/draw", json={"x": x, "y": 21, "color": "#00ff00"})
    assert client.get("/undo/state").json()["available"] == 9
    for x in range(14, 16):
        client.post("/draw", json={"x": x, "y": 21, "color": "#0000ff"})
    assert client.get("/undo/state").json()["available"] == 10
    targets = []
    for number in range(10):
        result = client.post("/undo", headers={"X-Operation-ID": f"bounded-{number}"}).json()
        targets.append(result.get("x"))
    assert 0 not in targets and targets[-1] == 1  # oldest entry was evicted permanently


def test_undo_operation_id_is_idempotent_and_new_ids_advance_stack():
    client = TestClient(main.app)
    client.get("/")
    for x in range(2):
        client.post("/draw", json={"x": x, "y": 22, "color": "#ff0000"})
    first = client.post("/undo", headers={"X-Operation-ID": "same-undo"}).json()
    duplicate = client.post("/undo", headers={"X-Operation-ID": "same-undo"}).json()
    assert duplicate == first
    second = client.post("/undo", headers={"X-Operation-ID": "next-undo"}).json()
    assert second["status"] == "undone" and second["x"] != first["x"]


def test_undo_history_isolated_by_session_and_survives_refresh():
    alice, bob = TestClient(main.app), TestClient(main.app)
    alice.get("/")
    bob.get("/")
    alice.post("/draw", json={"x": 1, "y": 23, "color": "#ff0000"})
    bob.post("/draw", json={"x": 2, "y": 23, "color": "#0000ff"})
    assert alice.get("/undo/state").json()["available"] == 1
    assert bob.get("/undo/state").json()["available"] == 1
    alice.get("/")
    assert alice.get("/undo/state").json()["available"] == 1
    result = alice.post("/undo", headers={"X-Operation-ID": "alice-only"}).json()
    assert result["x"] == 1
    assert bob.get("/undo/state").json()["available"] == 1


def test_clear_is_one_undo_action_and_undo_preserves_later_overwrite():
    alice, bob = TestClient(main.app), TestClient(main.app)
    alice.get("/")
    bob.get("/")
    for x in (0, 25, 1):
        alice.post("/draw", json={"x": x, "y": 24, "color": "#ff0000"})
    assert alice.delete("/clear", headers={"X-Operation-ID": "alice-clear-undo"}).status_code == 200
    assert alice.get("/undo/state").json()["available"] == 4
    bob.post("/draw", json={"x": 25, "y": 24, "color": "#0000ff"})
    clear_undo = alice.post("/undo", headers={"X-Operation-ID": "undo-clear-once"}).json()
    assert clear_undo["status"] == "partially_skipped"
    assert clear_undo["restored"] == 2 and clear_undo["skipped"] == 1
    assert main.pixels["25,24"]["color"] == "#0000FF"
    next_undo = alice.post("/undo", headers={"X-Operation-ID": "undo-before-clear"}).json()
    assert next_undo["status"] == "undone"
    assert next_undo["x"] == 1


def test_clear_undo_recovers_partial_shard_failure_with_same_operation_id(monkeypatch):
    client = TestClient(main.app)
    client.get("/")
    client.post("/draw", json={"x": 0, "y": 30, "color": "#ff0000"})
    client.post("/draw", json={"x": 25, "y": 30, "color": "#00ff00"})
    assert client.delete("/clear", headers={"X-Operation-ID": "cross-clear-undo"}).status_code == 200
    original = main.request_shard
    fail = {"yes": True}

    async def fail_second_tile(shard_id, method, path, *, params=None, body=None):
        if path.endswith("/undo-clear") and "/tile-01-01/" in path and fail["yes"]:
            fail["yes"] = False
            raise main.ShardRequestError(shard_id, "simulated shard outage")
        return await original(shard_id, method, path, params=params, body=body)

    monkeypatch.setattr(main, "request_shard", fail_second_tile)
    first = client.post("/undo", headers={"X-Operation-ID": "retry-cross-undo"})
    assert first.status_code == 503
    assert client.get("/undo/state").json()["available"] == 3
    monkeypatch.setattr(main, "request_shard", original)
    retry = client.post("/undo", headers={"X-Operation-ID": "retry-cross-undo"})
    assert retry.status_code == 200
    assert retry.json()["status"] == "undone"
    assert set(client.get("/state").json()["pixels"]) == {"0,30", "25,30"}
    assert client.post("/undo", headers={"X-Operation-ID": "retry-cross-undo"}).json() == retry.json()


def test_clear_undo_history_survives_coordinator_restart():
    client = TestClient(main.app)
    client.get("/")
    token = client.cookies[main.SESSION_COOKIE]
    client.post("/draw", json={"x": 9, "y": 31, "color": "#abcdef"})
    assert client.delete("/clear", headers={"X-Operation-ID": "restart-clear"}).status_code == 200
    assert client.get("/undo/state").json()["available"] == 2
    client.close()
    main.sessions.clear()
    restarted = TestClient(main.app)
    restarted.cookies.set(main.SESSION_COOKIE, token)
    assert restarted.get("/undo/state").json()["available"] == 2
    undone = restarted.post("/undo", headers={"X-Operation-ID": "restart-clear-undo"})
    assert undone.status_code == 200 and undone.json()["status"] == "undone"
    assert restarted.get("/state").json()["pixels"] == {"9,31": "#ABCDEF"}


def test_undo_action_survives_coordinator_restart():
    client = TestClient(main.app)
    client.get("/")
    token = client.cookies[main.SESSION_COOKIE]
    client.post("/draw", json={"x": 11, "y": 12, "color": "#abcdef"})
    assert client.get("/undo/state").json()["available"] == 1
    client.get("/")  # refresh uses coordinator history rather than browser memory
    assert client.get("/undo/state").json()["available"] == 1
    client.close()
    main.sessions.clear()
    restarted = TestClient(main.app)
    restarted.cookies.set(main.SESSION_COOKIE, token)
    result = restarted.post("/undo", headers={"X-Operation-ID": "restart-undo"})
    assert result.status_code == 200
    assert result.json()["status"] == "undone"
    assert restarted.get("/state").json()["pixels"] == {}


def test_rolling_undo_schema_migrates_existing_committed_draw_history():
    database = main.OWNERSHIP_DB_PATH
    with sqlite3.connect(database) as connection:
        connection.execute("""CREATE TABLE user_draw_actions (
            operation_id TEXT PRIMARY KEY,user_id TEXT NOT NULL,action_order INTEGER NOT NULL,
            shard_id TEXT NOT NULL,tile_id TEXT NOT NULL,x INTEGER NOT NULL,y INTEGER NOT NULL,
            color TEXT NOT NULL,previous_pixel TEXT,epoch INTEGER NOT NULL,sequence INTEGER,
            status TEXT NOT NULL,undone INTEGER NOT NULL DEFAULT 0,UNIQUE(user_id,action_order))""")
        for number in range(11):
            connection.execute("INSERT INTO user_draw_actions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                f"legacy-{number}", "legacy-user", number + 1, "shard-1", "tile-00-00",
                number, 0, "#FF0000", None, 1, number + 1, "committed", int(number == 0),
            ))
    with main.ownership_db() as connection:
        states = {row["action_id"]: row["status"] for row in connection.execute(
            "SELECT action_id,status FROM user_undo_history WHERE user_id='legacy-user'")}
    assert len(states) == 11
    assert states["legacy-0"] == "consumed"
    assert main.undo_history_count("legacy-user") == 10


def test_multiple_tabs_sharing_a_session_receive_authoritative_undo_count():
    client = TestClient(main.app)
    client.get("/")
    with client.websocket_connect("/ws") as first, client.websocket_connect("/ws") as second:
        assert first.receive_json()["undo_available"] == 0
        assert second.receive_json()["undo_available"] == 0
        client.post("/draw", json={"x": 14, "y": 15, "color": "#abcdef"})
        assert first.receive_json()["type"] == "draw"
        assert first.receive_json() == {"type": "undo_state", "available": 1, "limit": 10}
        assert second.receive_json()["type"] == "draw"
        assert second.receive_json() == {"type": "undo_state", "available": 1, "limit": 10}
        with client.websocket_connect("/ws") as reconnected:
            assert reconnected.receive_json()["undo_available"] == 1
            undo = client.post("/undo", headers={"X-Operation-ID": "multi-tab-undo"})
            assert undo.status_code == 200
            for socket in (first, second, reconnected):
                assert socket.receive_json()["type"] == "undo"
                assert socket.receive_json() == {"type": "undo_state", "available": 0, "limit": 10}
            duplicate = client.post("/undo", headers={"X-Operation-ID": "multi-tab-undo"})
            assert duplicate.json() == undo.json()
            assert client.get("/undo/state").json() == {"available": 0, "limit": 10}


def test_reconnect_snapshot_recovers_missed_draw_and_clear():
    client = TestClient(main.app)
    client.get("/")
    with client.websocket_connect("/ws") as socket:
        assert socket.receive_json()["type"] == "state"
        client.post("/draw", json={"x": 1, "y": 1, "color": "#ff0000"})
        assert socket.receive_json()["sequence"] == 1

    # Both operations happen while this browser has no WebSocket connection.
    client.post("/draw", json={"x": 2, "y": 2, "color": "#00ff00"})
    client.delete("/clear")
    client.post("/draw", json={"x": 3, "y": 3, "color": "#0000ff"})
    with client.websocket_connect("/ws") as socket:
        state = socket.receive_json()
        assert state["type"] == "state"
        assert state["pixels"] == {"3,3": "#0000FF"}
        assert state["positions"] == {
            "tile-00-00": {"epoch": 1, "sequence": 4},
        }


def test_clients_connecting_at_different_times_get_current_cursors():
    early = TestClient(main.app)
    late = TestClient(main.app)
    early.get("/")
    late.get("/")
    with early.websocket_connect("/ws") as early_socket:
        assert early_socket.receive_json()["positions"] == {}
        early.post("/draw", json={"x": 5, "y": 6, "color": "#ff0000"})
        event = early_socket.receive_json()
        assert event["sequence"] == 1
        assert early_socket.receive_json() == {"type": "undo_state", "available": 1, "limit": 10}
        with late.websocket_connect("/ws") as late_socket:
            late_state = late_socket.receive_json()
            assert late_state["pixels"] == {"5,6": "#FF0000"}
            assert late_state["positions"] == {"tile-00-00": {"epoch": 1, "sequence": 1}}
            late.post("/draw", json={"x": 6, "y": 6, "color": "#00ff00"})
            assert early_socket.receive_json()["sequence"] == 2
            assert late_socket.receive_json()["sequence"] == 2
            assert late_socket.receive_json() == {"type": "undo_state", "available": 1, "limit": 10}


def test_duplicate_draw_request_does_not_emit_duplicate_websocket_event():
    client = TestClient(main.app)
    client.get("/")

    class Recorder:
        messages = []

        async def send_json(self, message):
            self.messages.append(message)

    recorder = Recorder()
    main.manager.active_connections.append(recorder)
    payload = {"x": 5, "y": 5, "color": "#ff0000", "operation_id": "same-draw"}
    assert client.post("/draw", json=payload).status_code == 200
    assert client.post("/draw", json=payload).status_code == 200
    assert len(recorder.messages) == 1
    assert recorder.messages[0]["sequence"] == 1
    assert client.get("/undo/state").json() == {"available": 1, "limit": 10}


def test_reconnect_after_coordinator_memory_restart_uses_durable_shard_state():
    client = TestClient(main.app)
    client.get("/")
    client.post("/draw", json={"x": 10, "y": 10, "color": "#abcdef"})
    token = client.cookies[main.SESSION_COOKIE]
    client.close()
    main.sessions.clear()
    main.manager.active_connections.clear()

    restarted_client = TestClient(main.app)
    restarted_client.cookies.set(main.SESSION_COOKIE, token)
    with restarted_client.websocket_connect("/ws") as socket:
        state = socket.receive_json()
        assert state["pixels"] == {"10,10": "#ABCDEF"}
        assert state["positions"] == {"tile-00-00": {"epoch": 1, "sequence": 1}}
def test_session_survives_coordinator_memory_reset_and_retains_clear_rights():
    client = TestClient(main.app)
    client.get("/")
    token = client.cookies[main.SESSION_COOKIE]
    owner = main.sessions[token]
    client.post("/draw", json={"x": 4, "y": 5, "color": "#ff0000"})
    main.sessions.clear()
    assert main.session_for(token) == (token, owner)
    result = client.delete("/clear").json()
    assert result["status"] == "ok"
    assert result["cleared"] == 1
    assert result["operation_id"]


def test_existing_session_table_is_migrated_without_losing_identity():
    main.OWNERSHIP_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(main.OWNERSHIP_DB_PATH) as connection:
        connection.execute("CREATE TABLE sessions (token TEXT PRIMARY KEY, user_id TEXT NOT NULL)")
        connection.execute("INSERT INTO sessions VALUES ('old-token', 'old-owner')")
    assert main.session_for("old-token") == ("old-token", "old-owner")
    assert main.known_session("old-token")


def test_partial_clear_reconciles_clients_and_reports_failure(monkeypatch):
    client = TestClient(main.app)
    client.get("/")
    client.post("/draw", json={"x": 0, "y": 0, "color": "#ff0000"})
    original = main.request_shard

    async def fail_one_clear(shard_id, method, path, *, params=None, body=None):
        if path.endswith("/prepare") and shard_id == "shard-2":
            raise main.ShardRequestError(shard_id, "simulated failure")
        return await original(shard_id, method, path, params=params, body=body)

    monkeypatch.setattr(main, "request_shard", fail_one_clear)
    with client.websocket_connect("/ws") as socket:
        assert socket.receive_json()["type"] == "state"
        response = client.delete("/clear", headers={"X-Operation-ID": "retry-me"})
        assert response.status_code == 503
        assert main.pixels == {"0,0": {"color": "#FF0000", "owner": next(iter(main.sessions.values()))}}
        monkeypatch.setattr(main, "request_shard", original)
        retried = client.delete("/clear", headers={"X-Operation-ID": "retry-me"})
        assert retried.status_code == 200
        assert retried.json()["cleared"] == 1
        assert socket.receive_json() == {
            "type": "clear", "pixels": [[0, 0]],
            "positions": [{"tile_id": "tile-00-00", "epoch": 1, "sequence": 2}],
        }
        client.post("/draw", json={"x": 0, "y": 0, "color": "#0000FF"})
        duplicate = client.delete("/clear", headers={"X-Operation-ID": "retry-me"})
        assert duplicate.status_code == 200
        assert main.pixels["0,0"]["color"] == "#0000FF"


def test_clear_recovery_finishes_after_a_participant_commit_failure(monkeypatch):
    original = main.request_shard

    class ConnectedBrowser:
        messages = []

        async def send_json(self, message):
            self.messages.append(message)

    browser = ConnectedBrowser()

    async def fail_one_commit(shard_id, method, path, *, params=None, body=None):
        if path.endswith("/commit") and shard_id == "shard-2":
            raise main.ShardRequestError(shard_id, "simulated commit outage")
        return await original(shard_id, method, path, params=params, body=body)

    monkeypatch.setattr(main, "request_shard", fail_one_commit)
    with TestClient(main.app) as client:
        client.get("/")
        _, user_id = main.session_for(client.cookies[main.SESSION_COOKIE])
        main.manager.connect(browser, user_id)
        client.post("/draw", json={"x": 0, "y": 0, "color": "#ff0000"})
        response = client.delete("/clear", headers={"X-Operation-ID": "commit-recovery"})
        assert response.status_code == 503
        with sqlite3.connect(main.OWNERSHIP_DB_PATH) as connection:
            phase = connection.execute(
                "SELECT phase FROM clear_operations WHERE operation_id='commit-recovery'"
            ).fetchone()[0]
        assert phase == "committing"

    # A new application lifespan retries the durable intent from the same coordinator DB.
    monkeypatch.setattr(main, "request_shard", original)
    with TestClient(main.app) as restarted_client:
        import time
        deadline = time.monotonic() + 3
        phase = "committing"
        while phase != "committed" and time.monotonic() < deadline:
            with sqlite3.connect(main.OWNERSHIP_DB_PATH) as connection:
                phase = connection.execute(
                    "SELECT phase FROM clear_operations WHERE operation_id='commit-recovery'"
                ).fetchone()[0]
            if phase != "committed":
                time.sleep(0.05)
        assert phase == "committed"
        assert restarted_client.get("/state").json()["pixels"] == {}
    state_messages = [message for message in browser.messages if message["type"] == "state"]
    assert state_messages[-1] == {"type": "state", "pixels": {}, "undo_available": 2,
                                   "positions": {"tile-00-00": {"epoch": 1, "sequence": 2}}}
    main.manager.disconnect(browser)


def test_recovered_cross_shard_clear_replays_from_tile_snapshots(tmp_path, monkeypatch):
    with ExitStack() as stack:
        shards = {
            shard_id: stack.enter_context(TestClient(create_shard_app(
                shard_id, 8001 + index, tmp_path / f"{shard_id}.sqlite3"
            )))
            for index, shard_id in enumerate(configured_shard_ids())
        }
        failure = {"enabled": True}

        async def request_real_shard(shard_id, method, path, *, params=None, body=None):
            if failure["enabled"] and shard_id == "shard-2" and path.endswith("/finalize"):
                raise main.ShardRequestError(shard_id, "injected partial Clear history finalization")
            response = shards[shard_id].request(method, path, params=params, json=body)
            if response.status_code >= 400:
                raise main.ShardRequestError(shard_id, response.text, response.status_code)
            return response.json()

        monkeypatch.setattr(main, "request_shard", request_real_shard)
        with TestClient(main.app) as coordinator:
            coordinator.get("/")
            assert coordinator.post("/draw", json={"x": 0, "y": 0, "color": "#ff0000"}).status_code == 200
            assert coordinator.post("/draw", json={"x": 25, "y": 0, "color": "#0000ff"}).status_code == 200
            baselines = {
                "tile-00-00": shards["shard-1"].get("/tiles/tile-00-00/snapshot").json(),
                "tile-00-01": shards["shard-2"].get("/tiles/tile-00-01/snapshot").json(),
            }
            response = coordinator.delete("/clear", headers={"X-Operation-ID": "history-recovery"})
            assert response.status_code == 503
            with sqlite3.connect(main.OWNERSHIP_DB_PATH) as connection:
                assert connection.execute(
                    "SELECT phase FROM clear_operations WHERE operation_id='history-recovery'"
                ).fetchone()[0] == "finalizing"
            # One participant has a local event, but global completion is pending.
            first_history = shards["shard-1"].get(
                "/tiles/tile-00-00/operations", params={"after": 1}
            ).json()["operations"]
            second_history = shards["shard-2"].get(
                "/tiles/tile-00-01/operations", params={"after": 1}
            ).json()["operations"]
            assert len(first_history) == 1
            assert second_history == []

        failure["enabled"] = False
        with TestClient(main.app) as restarted_coordinator:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                with sqlite3.connect(main.OWNERSHIP_DB_PATH) as connection:
                    phase = connection.execute(
                        "SELECT phase FROM clear_operations WHERE operation_id='history-recovery'"
                    ).fetchone()[0]
                if phase == "committed":
                    break
                time.sleep(0.05)
            assert phase == "committed"
            assert restarted_coordinator.get("/state").json()["pixels"] == {}

        destination = stack.enter_context(TestClient(create_shard_app(
            "shard-3", 8003, tmp_path / "restore.sqlite3"
        )))
        for tile_id, owner_shard in (("tile-00-00", "shard-1"), ("tile-00-01", "shard-2")):
            baseline = baselines[tile_id]
            assert destination.post(f"/tiles/{tile_id}/install", json={
                "epoch": 2, "last_sequence": baseline["last_sequence"],
                "pixels": baseline["pixels"], "operations": [],
            }).status_code == 200
            events = shards[owner_shard].get(
                f"/tiles/{tile_id}/operations", params={"after": baseline["last_sequence"]}
            ).json()["operations"]
            assert len(events) == 1
            assert events[0]["payload"]["clear_operation_id"] == "history-recovery"
            assert destination.post(f"/tiles/{tile_id}/import-operations", json={
                "epoch": 2, "operations": events,
            }).status_code == 200
            assert destination.get(f"/tiles/{tile_id}/snapshot").json()["pixels"] == []
