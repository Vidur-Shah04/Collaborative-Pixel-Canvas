from pathlib import Path
import uuid
from urllib.parse import urlsplit

from fastapi.testclient import TestClient
import httpx

from frontend import main as coordinator
from shard.main import create_app


def test_shard_health_reports_identity_database_and_version():
    database = Path(__file__).with_name(f".shard-test-{uuid.uuid4().hex}.sqlite3")
    try:
        app = create_app("shard-1", 9101, database)
        with TestClient(app) as client:
            response = client.get("/health")
            assert response.status_code == 200
            assert response.json() == {
                "shard_id": "shard-1",
                "status": "healthy",
                "database": "connected",
                "version": "0.2.0",
            }
            assert client.get("/info").json()["configured_port"] == 9101
    finally:
        database.unlink(missing_ok=True)


def test_shard_records_are_transactional_and_databases_are_isolated():
    suffix = uuid.uuid4().hex
    db_one = Path(__file__).with_name(f".shard-one-{suffix}.sqlite3")
    db_two = Path(__file__).with_name(f".shard-two-{suffix}.sqlite3")
    try:
        shard_one = create_app("shard-1", 8001, db_one)
        shard_two = create_app("shard-2", 8002, db_two)

        with TestClient(shard_one) as first, TestClient(shard_two) as second:
            write_response = first.post(
                "/records", json={"record_key": "only-one", "value": "persist-me"}
            )
            assert write_response.status_code == 201
            assert first.get("/records/only-one").json()["value"] == "persist-me"
            assert second.get("/records/only-one").status_code == 404
            assert first.get("/info").json()["database_location"] != second.get("/info").json()["database_location"]
    finally:
        for database in (db_one, db_two):
            database.unlink(missing_ok=True)


def test_shard_rejects_pixels_assigned_to_a_different_shard():
    database = Path(__file__).with_name(f".shard-owner-{uuid.uuid4().hex}.sqlite3")
    try:
        app = create_app("shard-1", 8001, database)
        with TestClient(app) as client:
            mismatched = client.post(
                "/pixels",
                json={
                    "x": 25,
                    "y": 0,
                    "tile_id": "tile-00-00",
                    "color": "#00ff00",
                    "owner": "session-b",
                },
            )
            assert mismatched.status_code == 422
            response = client.post(
                "/pixels",
                json={
                    "x": 25,
                    "y": 0,
                    "tile_id": "tile-00-01",
                    "color": "#00ff00",
                    "owner": "session-b",
                },
            )
            assert response.status_code == 409
            assert client.get("/pixels").json() == {"pixels": []}
    finally:
        database.unlink(missing_ok=True)


def test_shard_commits_and_clears_pixels_for_tiles_it_owns():
    database = Path(__file__).with_name(f".shard-pixel-{uuid.uuid4().hex}.sqlite3")
    try:
        app = create_app("shard-2", 8002, database)
        with TestClient(app) as client:
            response = client.post(
                "/pixels",
                json={
                    "x": 25,
                    "y": 0,
                    "tile_id": "tile-00-01",
                    "color": "#ff0000",
                    "owner": "session-a",
                },
            )
            assert response.status_code == 201
            overwritten = client.post(
                "/pixels",
                json={
                    "x": 25,
                    "y": 0,
                    "tile_id": "tile-00-01",
                    "color": "#00ff00",
                    "owner": "session-b",
                },
            )
            assert overwritten.status_code == 201
            assert response.json()["shard_id"] == "shard-2"
            assert client.get("/pixels").json()["pixels"] == [
                {
                    "x": 25,
                    "y": 0,
                    "tile_id": "tile-00-01",
                    "color": "#00FF00",
                    "owner": "session-b",
                }
            ]
            assert client.delete("/pixels", params={"user_id": "session-a"}).json() == {
                "removed": []
            }
            assert client.delete("/pixels", params={"user_id": "session-b"}).json() == {
                "removed": [{"x": 25, "y": 0}]
            }
            assert client.get("/pixels").json() == {"pixels": []}
    finally:
        database.unlink(missing_ok=True)


def test_shard_global_clear_removes_pixels_from_all_owners_and_records_history():
    database = Path(__file__).with_name(f".shard-global-clear-{uuid.uuid4().hex}.sqlite3")
    try:
        app = create_app("shard-2", 8002, database)
        with TestClient(app) as client:
            for x, owner in ((25, "session-a"), (26, "session-b")):
                response = client.post(
                    "/pixels",
                    json={
                        "x": x,
                        "y": 0,
                        "tile_id": "tile-00-01",
                        "color": "#ff0000",
                        "owner": owner,
                    },
                )
                assert response.status_code == 201

            prepared = client.post(
                "/clear/admin-clear/prepare",
                params={"user_id": "admin-global-clear", "clear_all": "true"},
            )
            assert prepared.status_code == 200
            assert len(prepared.json()["previous_pixels"]) == 2
            assert client.post("/clear/admin-clear/commit").status_code == 200
            finalized = client.post("/clear/admin-clear/finalize")
            assert finalized.status_code == 200
            assert client.get("/pixels").json() == {"pixels": []}

            operations = client.get("/tiles/tile-00-01/operations").json()["operations"]
            clear_payload = operations[-1]["payload"]
            assert clear_payload["kind"] == "clear"
            assert clear_payload["clear_all"] is True
            assert len(clear_payload["coordinates"]) == 2
    finally:
        database.unlink(missing_ok=True)


def test_coordinator_reports_live_shard_checks_and_unavailable_shards(monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "shard-health-test-token")
    monkeypatch.setenv(
        "SHARD_URLS",
        "shard-1=http://shard-1:8001,shard-2=http://shard-2:8002,shard-3=http://shard-3:8003",
    )
    inspected = []

    async def fake_inspect(shard_id: str, url: str) -> dict:
        inspected.append(shard_id)
        if shard_id == "shard-2":
            return {"shard_id": shard_id, "url": url, "status": "unavailable", "detail": "timeout"}
        return {"shard_id": shard_id, "url": url, "status": "healthy", "database": "connected"}

    monkeypatch.setattr(coordinator, "inspect_shard", fake_inspect)
    with TestClient(coordinator.app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/admin/shards").status_code == 403
        assert client.get("/admin/shards", headers={"X-Admin-Token": "wrong"}).status_code == 403
        assert inspected == []
        response = client.get("/admin/shards", headers={
            "X-Admin-Token": "shard-health-test-token",
        })

    assert response.status_code == 200
    assert [shard["shard_id"] for shard in response.json()["shards"]] == ["shard-1", "shard-2", "shard-3"]
    assert [shard["status"] for shard in response.json()["shards"]] == ["healthy", "unavailable", "healthy"]
    assert response.json()["shards"][0]["url"] == "http://shard-1:8001"
    assert inspected == ["shard-1", "shard-2", "shard-3"]


def test_coordinator_shard_registry_can_include_a_configured_fourth_shard(monkeypatch):
    monkeypatch.setenv(
        "SHARD_URLS",
        "shard-1=http://shard-1:8001,shard-2=http://shard-2:8002,"
        "shard-3=http://shard-3:8003,shard-4=http://shard-4:8004",
    )

    assert coordinator.configured_shards()[-1] == ("shard-4", "http://shard-4:8004")


class LocalShardHttpClient:
    """Route coordinator async HTTP probes to in-process shard TestClients."""

    def __init__(self, apps):
        self.apps = apps

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, url):
        parsed = urlsplit(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        if base not in self.apps:
            raise httpx.ConnectError("simulated unavailable shard")
        return self.apps[base].get(parsed.path)


def configure_runtime_registration(monkeypatch, tmp_path):
    monkeypatch.setattr(coordinator, "OWNERSHIP_DB_PATH", tmp_path / "ownership.sqlite3")
    monkeypatch.setenv("ADMIN_TOKEN", "registration-test-token")
    monkeypatch.setenv("SHARD_IDS", "shard-1,shard-2,shard-3")
    monkeypatch.setenv(
        "SHARD_URLS",
        "shard-1=http://shard-1:8001,shard-2=http://shard-2:8002,shard-3=http://shard-3:8003",
    )


def test_runtime_registration_validates_shard_and_persists_across_coordinator_restart(monkeypatch, tmp_path):
    configure_runtime_registration(monkeypatch, tmp_path)
    shard_db = tmp_path / "shard-4.sqlite3"
    shard = TestClient(create_app("shard-4", 8004, shard_db))
    apps = {"http://shard-4:8004": shard}
    monkeypatch.setattr(coordinator.httpx, "AsyncClient", lambda **_kwargs: LocalShardHttpClient(apps))
    payload = {"shard_id": "shard-4", "base_url": "http://shard-4:8004/"}
    headers = {"X-Admin-Token": "registration-test-token"}

    with TestClient(coordinator.app) as client:
        invalid_url = client.post("/admin/shards/register", headers=headers,
                                  json={"shard_id": "shard-4", "base_url": "ftp://shard-4:8004"})
        assert invalid_url.status_code == 422
        response = client.post("/admin/shards/register", json=payload, headers=headers)
        assert response.status_code == 200
        assert response.json() == {"status": "registered", "shard_id": "shard-4",
                                   "base_url": "http://shard-4:8004", "membership": "registered"}
        assert "shard-4" in coordinator.routing_shard_ids()
        assert coordinator.shard_urls_by_id()["shard-4"] == "http://shard-4:8004"
        async def healthy_inspection(shard_id, url):
            return {"shard_id": shard_id, "url": url, "status": "healthy"}

        monkeypatch.setattr(coordinator, "inspect_shard", healthy_inspection)
        overview = client.get("/admin/shards", headers=headers).json()["shards"]
        member = next(item for item in overview if item["shard_id"] == "shard-4")
        assert member["membership"] == "registered"

        duplicate = client.post("/admin/shards/register", json=payload, headers=headers)
        assert duplicate.status_code == 200
        conflicting = client.post("/admin/shards/register", headers=headers,
                                  json={"shard_id": "shard-4", "base_url": "http://other:8004"})
        assert conflicting.status_code == 409
        configured = client.post("/admin/shards/register", headers=headers,
                                 json={"shard_id": "shard-1", "base_url": "http://other:8001"})
        assert configured.status_code == 409
        assert client.post("/admin/shards/register", json=payload).status_code == 403
        assert client.post("/admin/shards/register", headers=headers,
                           json={"shard_id": "bad/id", "base_url": "http://shard-4:8004"}).status_code == 422

    # A new coordinator app instance reads the same SQLite member registry.
    with TestClient(coordinator.app):
        assert ("shard-4", "http://shard-4:8004") in coordinator.registered_shards()
        assert "shard-4" in coordinator.routing_shard_ids()
    shard.close()


def test_runtime_registration_rejects_unavailable_and_mismatched_shards(monkeypatch, tmp_path):
    configure_runtime_registration(monkeypatch, tmp_path)
    shard = TestClient(create_app("shard-2", 8002, tmp_path / "shard-2.sqlite3"))
    apps = {"http://shard-2:8002": shard}
    monkeypatch.setattr(coordinator.httpx, "AsyncClient", lambda **_kwargs: LocalShardHttpClient(apps))
    headers = {"X-Admin-Token": "registration-test-token"}
    with TestClient(coordinator.app) as client:
        unavailable = client.post("/admin/shards/register", headers=headers,
                                  json={"shard_id": "shard-4", "base_url": "http://missing:8004"})
        assert unavailable.status_code == 503
        mismatched = client.post("/admin/shards/register", headers=headers,
                                 json={"shard_id": "shard-4", "base_url": "http://shard-2:8002"})
        assert mismatched.status_code == 409
        assert coordinator.registered_shards() == []
    shard.close()
