import pytest
from fastapi.testclient import TestClient

from frontend.main import pixel_snapshot_digest, replay_global_history
from shard.main import create_app


def empty_checkpoint():
    pixels = []
    return {
        "checkpoint_id": "baseline",
        "commit_position": 0,
        "tiles": [{
            "tile_id": "tile-00-00", "epoch": 1, "sequence": 0,
            "pixels": pixels, "digest": pixel_snapshot_digest(pixels),
        }],
    }


def draw_event(position=1, sequence=1):
    pixel = {"x": 1, "y": 2, "color": "#FF0000", "owner": "alice"}
    return {
        "operation_id": "draw-1", "operation_type": "draw", "user_id": "alice",
        "commit_position": position, "tiles": ["tile-00-00"],
        "positions": [{"tile_id": "tile-00-00", "epoch": 1, "sequence": sequence}],
        "changes": [{"x": 1, "y": 2, "before": None, "after": pixel}],
    }


def test_global_history_replays_ordered_canvas_delta():
    pixels = replay_global_history(empty_checkpoint(), [draw_event()], 1)
    assert pixels == {"1,2": "#FF0000"}


@pytest.mark.parametrize("event,through", [(draw_event(position=2), 2), (draw_event(sequence=2), 1)])
def test_global_history_rejects_commit_or_tile_sequence_gaps(event, through):
    with pytest.raises(ValueError):
        replay_global_history(empty_checkpoint(), [event], through)


def test_global_history_rejects_wrong_before_state():
    event = draw_event()
    event["changes"][0]["before"] = {
        "x": 1, "y": 2, "color": "#00FF00", "owner": "alice",
    }
    with pytest.raises(ValueError, match="before-state mismatch"):
        replay_global_history(empty_checkpoint(), [event], 1)


def test_global_commit_order_is_separate_from_tile_sequence_numbers():
    manifest = {
        "checkpoint_id": "two-tile-baseline", "commit_position": 0,
        "tiles": [
            {"tile_id": tile_id, "epoch": 1, "sequence": sequence,
             "pixels": [], "digest": pixel_snapshot_digest([])}
            for tile_id, sequence in (("tile-00-00", 4), ("tile-00-01", 10))
        ],
    }
    events = [
        {"operation_id": "tile-a", "commit_position": 1, "tiles": ["tile-00-00"],
         "positions": [{"tile_id": "tile-00-00", "epoch": 1, "sequence": 5}],
         "changes": [{"x": 1, "y": 2, "before": None,
                      "after": {"x": 1, "y": 2, "color": "#FF0000", "owner": "alice"}}]},
        {"operation_id": "tile-b", "commit_position": 2, "tiles": ["tile-00-01"],
         "positions": [{"tile_id": "tile-00-01", "epoch": 1, "sequence": 11}],
         "changes": [{"x": 26, "y": 2, "before": None,
                      "after": {"x": 26, "y": 2, "color": "#0000FF", "owner": "bob"}}]},
    ]
    assert replay_global_history(manifest, events, 2) == {
        "1,2": "#FF0000", "26,2": "#0000FF",
    }


def test_coordinated_snapshot_restore_replays_local_suffix(tmp_path):
    app = create_app("shard-1", 8001, tmp_path / "shard.sqlite3")
    tile_id = "tile-00-00"
    with TestClient(app) as client:
        first = {"x": 1, "y": 2, "tile_id": tile_id, "color": "#ff0000",
                 "owner": "alice", "epoch": 1, "operation_id": "draw-1"}
        assert client.post("/pixels", json=first).status_code == 201
        snapshot = client.get(f"/tiles/{tile_id}/snapshot").json()
        later = {**first, "color": "#0000ff", "operation_id": "draw-2"}
        assert client.post("/pixels", json=later).status_code == 201

        restored = client.post(f"/tiles/{tile_id}/snapshots/coordinated", json={
            "checkpoint_id": "baseline", "epoch": snapshot["epoch"],
            "last_sequence": snapshot["last_sequence"], "pixels": snapshot["pixels"],
        })
        assert restored.status_code == 200, restored.text
        assert restored.json()["last_sequence"] == 2
        assert client.get("/pixels").json()["pixels"][0]["color"] == "#0000FF"
