"""Real-container checks. Start the Compose project and set RUN_DOCKER_INTEGRATION=1."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen
from urllib.parse import urlsplit
import uuid

import pytest
from websockets.sync.client import connect as websocket_connect

pytestmark = pytest.mark.integration

if os.getenv("RUN_DOCKER_INTEGRATION") != "1":
    pytest.skip("set RUN_DOCKER_INTEGRATION=1 to run against real containers", allow_module_level=True)
if shutil.which("docker") is None:
    pytest.skip("Docker CLI is not installed", allow_module_level=True)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
COORDINATOR_URL = os.getenv("COORDINATOR_URL", "http://127.0.0.1:8000")


def request_json(url: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data=data, method=method)
    admin_token = os.getenv("ADMIN_TOKEN")
    if admin_token and urlsplit(url).path.startswith("/admin/"):
        request.add_header("X-Admin-Token", admin_token)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except HTTPError as exc:
        return exc.code, json.loads(exc.read())


def browser_json(
    browser, url: str, method: str = "GET", payload: dict | None = None
) -> tuple[int, dict]:
    data = json.dumps(payload).encode() if payload is not None else None
    request = Request(url, data=data, method=method)
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with browser.open(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except HTTPError as exc:
        return exc.code, json.loads(exc.read())


def compose(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", "compose", *args], cwd=PROJECT_ROOT, check=check,
        capture_output=True, text=True, timeout=60,
    )


def isolated_compose(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run lifecycle commands only against the uniquely named fault-test project."""
    project = os.getenv("COMPOSE_PROJECT_NAME", "")
    if os.getenv("RUN_FAULT_INJECTION") != "1" or not re.fullmatch(r"canvas-fault-[0-9a-f]{12}", project):
        raise RuntimeError("isolated Docker test requires a generated canvas-fault project")
    return subprocess.run(
        ["docker", "compose", "-p", project,
         "-f", str(PROJECT_ROOT / "docker-compose.yml"),
         "-f", str(PROJECT_ROOT / "docker-compose.fault-isolated.yml"), *args],
        cwd=PROJECT_ROOT, check=check, capture_output=True, text=True, timeout=60,
    )


def wait_for_all_shards(timeout: int = 40) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status, overview = request_json(f"{COORDINATOR_URL}/admin/shards")
            if status == 200 and len(overview["shards"]) == 3 and all(
                shard["status"] == "healthy" for shard in overview["shards"]
            ):
                return
        except (URLError, TimeoutError, OSError):
            pass
        time.sleep(1)
    pytest.fail("all isolated shards did not become healthy in time")


def call_container_shard(shard: str, port: int, path: str, method: str = "GET", payload: dict | None = None):
    script = (
        "import json, urllib.request; "
        f"data={json.dumps(json.dumps(payload))}; "
        f"body=data.encode() if {payload is not None!r} else None; "
        f"request=urllib.request.Request('http://127.0.0.1:{port}{path}', data=body, method={method!r}); "
        "request.add_header('Content-Type','application/json') if body else None; "
        "print(urllib.request.urlopen(request, timeout=5).read().decode())"
    )
    result = compose("exec", "-T", shard, "python", "-c", script)
    return json.loads(result.stdout)


def post_container_shard_status(shard: str, port: int, path: str, payload: dict) -> tuple[int, dict]:
    script = f"""import json, urllib.request, urllib.error
payload = json.loads({json.dumps(json.dumps(payload))})
data = json.dumps(payload).encode()
request = urllib.request.Request('http://127.0.0.1:{port}{path}', data=data, method='POST')
request.add_header('Content-Type', 'application/json')
try:
    response = urllib.request.urlopen(request, timeout=5)
    code, body = response.status, response.read()
except urllib.error.HTTPError as error:
    code, body = error.code, error.read()
print(json.dumps({{'status': code, 'body': json.loads(body)}}))
"""
    result = compose("exec", "-T", shard, "python", "-c", script)
    response = json.loads(result.stdout)
    return response["status"], response["body"]


def open_browser_session():
    cookie_jar = CookieJar()
    browser = build_opener(HTTPCookieProcessor(cookie_jar))
    with browser.open(f"{COORDINATOR_URL}/", timeout=5):
        pass
    session_cookie = next(cookie.value for cookie in cookie_jar if cookie.name == "canvas_session")
    return browser, session_cookie


def websocket_url() -> str:
    base_url = COORDINATOR_URL.rstrip("/")
    return base_url.replace("http://", "ws://", 1).replace("https://", "wss://", 1) + "/ws"


def volume_name(shard: str) -> str:
    container_id = compose("ps", "-q", shard).stdout.strip()
    details = subprocess.check_output(["docker", "inspect", container_id], text=True)
    container = json.loads(details)[0]
    return next(mount["Name"] for mount in container["Mounts"] if mount["Destination"] == "/data")


def test_compose_shards_use_isolated_volumes_and_keep_records_after_restart():
    try:
        with urlopen(f"{COORDINATOR_URL}/health", timeout=2) as response:
            assert response.status == 200
    except (URLError, TimeoutError) as exc:
        pytest.fail(f"Coordinator is not running at {COORDINATOR_URL}: {exc}")

    status, overview = request_json(f"{COORDINATOR_URL}/admin/shards")
    assert status == 200
    shards = overview["shards"]
    assert [shard["shard_id"] for shard in shards] == ["shard-1", "shard-2", "shard-3"]
    assert all(shard["status"] == "healthy" for shard in shards)
    assert [shard["url"] for shard in shards] == [
        "http://shard-1:8001", "http://shard-2:8002", "http://shard-3:8003"
    ]

    volumes = [volume_name(shard) for shard in ("shard-1", "shard-2", "shard-3")]
    assert len(set(volumes)) == 3

    browser_a, cookie_a = open_browser_session()
    browser_b, cookie_b = open_browser_session()
    assert cookie_a != cookie_b

    # Keep the required test coordinates, but restore any pre-existing canvas
    # records after the test so repeated runs do not leave test pixels behind.
    test_coordinates = {(25, 0), (26, 0)}
    original_records = {
        (pixel["x"], pixel["y"]): pixel
        for pixel in call_container_shard("shard-2", 8002, "/pixels")["pixels"]
        if (pixel["x"], pixel["y"]) in test_coordinates
    }
    baseline_status, baseline = request_json(f"{COORDINATOR_URL}/state")
    assert baseline_status == 200
    assert set(baseline) == {"pixels", "positions"}

    try:
        with (
            websocket_connect(
                websocket_url(), additional_headers={"Cookie": f"canvas_session={cookie_a}"},
                open_timeout=5, close_timeout=5,
            ) as socket_a,
            websocket_connect(
                websocket_url(), additional_headers={"Cookie": f"canvas_session={cookie_b}"},
                open_timeout=5, close_timeout=5,
            ) as socket_b,
        ):
            initial_a = json.loads(socket_a.recv(timeout=5))
            initial_b = json.loads(socket_b.recv(timeout=5))
            # /state is shared canvas data; WebSocket state also carries the
            # per-session undo count used to render the Undo control.
            expected_initial = {"type": "state", "pixels": baseline["pixels"],
                                "positions": baseline["positions"], "undo_available": 0}
            assert initial_a == expected_initial
            assert initial_b == expected_initial

            status, operation_a = browser_json(
                browser_a, f"{COORDINATOR_URL}/draw", "POST",
                {"x": 25, "y": 0, "color": "#abcdef"},
            )
            assert status == 200
            assert operation_a["tile_id"] == "tile-00-01"
            assert operation_a["shard_id"] == "shard-2"
            expected_a = {"type": "draw", "x": 25, "y": 0, "color": "#ABCDEF",
                          "tile_id": operation_a["tile_id"], "epoch": operation_a["epoch"],
                          "sequence": operation_a["sequence"]}
            assert json.loads(socket_a.recv(timeout=5)) == expected_a
            assert json.loads(socket_b.recv(timeout=5)) == expected_a
            assert json.loads(socket_a.recv(timeout=5)) == {
                "type": "undo_state", "available": 1, "limit": 10,
            }

            shard_two_pixels = call_container_shard("shard-2", 8002, "/pixels")["pixels"]
            shard_one_pixels = call_container_shard("shard-1", 8001, "/pixels")["pixels"]
            record_a = next(
                pixel for pixel in shard_two_pixels
                if (pixel["x"], pixel["y"]) == (25, 0)
            )
            assert record_a["tile_id"] == "tile-00-01"
            assert record_a["color"] == "#ABCDEF"
            assert not any((pixel["x"], pixel["y"]) == (25, 0) for pixel in shard_one_pixels)

            rejected_status, _ = post_container_shard_status(
                "shard-1", 8001, "/pixels",
                {
                    "x": 25, "y": 0, "tile_id": "tile-00-01",
                    "color": "#112233", "owner": f"integration-rejected-{uuid.uuid4().hex}",
                },
            )
            assert rejected_status == 409
            assert not any(
                (pixel["x"], pixel["y"]) == (25, 0)
                for pixel in call_container_shard("shard-1", 8001, "/pixels")["pixels"]
            )

            refreshed_status, refreshed = browser_json(browser_b, f"{COORDINATOR_URL}/state")
            assert refreshed_status == 200
            assert refreshed["pixels"]["25,0"] == "#ABCDEF"

            with websocket_connect(
                websocket_url(), additional_headers={"Cookie": f"canvas_session={cookie_a}"},
                open_timeout=5, close_timeout=5,
            ) as socket_a_with_undo:
                snapshot_with_undo = json.loads(socket_a_with_undo.recv(timeout=5))
            assert snapshot_with_undo == {
                "type": "state", "pixels": refreshed["pixels"],
                "positions": refreshed["positions"], "undo_available": 1,
            }

            status, operation_b = browser_json(
                browser_b, f"{COORDINATOR_URL}/draw", "POST",
                {"x": 26, "y": 0, "color": "#fedcba"},
            )
            assert status == 200
            assert operation_b["tile_id"] == "tile-00-01"
            assert operation_b["shard_id"] == "shard-2"
            expected_b = {"type": "draw", "x": 26, "y": 0, "color": "#FEDCBA",
                          "tile_id": operation_b["tile_id"], "epoch": operation_b["epoch"],
                          "sequence": operation_b["sequence"]}
            assert json.loads(socket_a.recv(timeout=5)) == expected_b
            assert json.loads(socket_b.recv(timeout=5)) == expected_b
    finally:
        # These sessions were created only for this test, so owner-scoped clear
        # removes its writes without affecting records owned by other sessions.
        browser_json(browser_a, f"{COORDINATOR_URL}/clear", "DELETE")
        browser_json(browser_b, f"{COORDINATOR_URL}/clear", "DELETE")
        for record in original_records.values():
            call_container_shard("shard-2", 8002, "/pixels", "POST", record)

    record_key = f"integration-{uuid.uuid4().hex}"
    record = {"record_key": record_key, "value": "survives-restart"}
    written = call_container_shard("shard-1", 8001, "/records", "POST", record)
    assert written["value"] == "survives-restart"
    with pytest.raises(subprocess.CalledProcessError):
        call_container_shard("shard-2", 8002, f"/records/{record_key}")

    compose("restart", "shard-1")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            health_status, current = request_json(f"{COORDINATOR_URL}/admin/shards")
            if health_status == 200 and all(s["status"] == "healthy" for s in current["shards"]):
                break
        except (URLError, TimeoutError):
            pass
        time.sleep(1)
    else:
        pytest.fail("shard-1 did not return to healthy status after restart")

    restored = call_container_shard("shard-1", 8001, f"/records/{record_key}")
    assert restored["value"] == "survives-restart"


@pytest.mark.skipif(os.getenv("RUN_FAULT_INJECTION") != "1", reason="requires disposable Compose data")
def test_transfer_recovers_after_coordinator_restart_and_destination_outage():
    """A fenced tile becomes writable on its new shard without a second admin call."""
    tile_x, tile_y = 0, 25  # tile-01-00 starts on shard-2
    token = os.environ["ADMIN_TOKEN"]
    browser, _ = open_browser_session()
    compose("stop", "shard-3")
    try:
        request = Request(
            f"{COORDINATOR_URL}/admin/tiles/{tile_x}/{tile_y}/transfer?destination=shard-3",
            data=b"", method="POST", headers={"X-Admin-Token": token},
        )
        with pytest.raises(HTTPError) as failed:
            urlopen(request, timeout=10)
        assert failed.value.code == 503
        # Copy has not fenced the source yet, so this write must still work.
        source_write = {"x": tile_x, "y": tile_y, "color": "#123456",
                        "operation_id": f"fault-injection-source-write-{uuid.uuid4().hex}"}
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status, result = browser_json(browser, f"{COORDINATOR_URL}/draw", "POST", source_write)
            if status == 200:
                break
            assert status == 503, result
            time.sleep(0.2)
        else:
            pytest.fail("source shard did not accept a draw while destination remained unavailable")
        compose("restart", "coordinator")
    finally:
        compose("start", "shard-3")

    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        try:
            status, result = browser_json(browser, f"{COORDINATOR_URL}/draw", "POST",
                                          {"x": tile_x, "y": tile_y, "color": "#123456"})
            if status == 200 and result["shard_id"] == "shard-3":
                assert result["epoch"] == 2
                browser_json(browser, f"{COORDINATOR_URL}/clear", "DELETE")
                return
        except (URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(1)
    pytest.fail("coordinator did not automatically finish the pending transfer")


@pytest.mark.skipif(os.getenv("RUN_FAULT_INJECTION") != "1", reason="requires disposable Compose data")
def test_transfer_recovers_when_source_returns():
    """A source outage during copy leaves a retryable transfer record."""
    tile_x, tile_y = 50, 0  # tile-00-02 starts on shard-3
    token = os.environ["ADMIN_TOKEN"]
    compose("stop", "shard-3")
    try:
        request = Request(
            f"{COORDINATOR_URL}/admin/tiles/{tile_x}/{tile_y}/transfer?destination=shard-1",
            data=b"", method="POST", headers={"X-Admin-Token": token},
        )
        with pytest.raises(HTTPError) as failed:
            urlopen(request, timeout=10)
        assert failed.value.code == 503
    finally:
        compose("start", "shard-3")

    browser, _ = open_browser_session()
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        try:
            status, result = browser_json(browser, f"{COORDINATOR_URL}/draw", "POST",
                                          {"x": tile_x, "y": tile_y, "color": "#654321"})
            if status == 200 and result["shard_id"] == "shard-1":
                assert result["epoch"] == 2
                browser_json(browser, f"{COORDINATOR_URL}/clear", "DELETE")
                return
        except (URLError, TimeoutError, ConnectionError):
            pass
        time.sleep(1)
    pytest.fail("coordinator did not recover after the source returned")


@pytest.mark.skipif(os.getenv("RUN_FAULT_INJECTION") != "1", reason="requires disposable Compose data")
def test_admin_hash_verification_survives_isolated_service_restarts():
    """A reconstructed cross-shard canvas retains its reference hash over restarts."""
    token = os.environ["ADMIN_TOKEN"]
    project = os.getenv("COMPOSE_PROJECT_NAME", "")
    if not re.fullmatch(r"canvas-fault-[0-9a-f]{12}", project):
        pytest.fail("hash recovery test must run in the generated isolated Compose project")

    browser, _ = open_browser_session()
    coordinates = ((0, 0, "#112233"), (25, 0, "#445566"), (50, 0, "#778899"))
    shard_stopped = False

    def verify(expected: str) -> tuple[int, dict]:
        request = Request(
            f"{COORDINATOR_URL}/admin/hash/verify",
            data=json.dumps({"expected_hash": expected}).encode(), method="POST",
            headers={"Content-Type": "application/json", "X-Admin-Token": token},
        )
        try:
            with urlopen(request, timeout=8) as response:
                return response.status, json.loads(response.read())
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    try:
        for x, y, color in coordinates:
            status, result = browser_json(
                browser, f"{COORDINATOR_URL}/draw", "POST", {"x": x, "y": y, "color": color}
            )
            assert status == 200, result
        status, reference = request_json(f"{COORDINATOR_URL}/hash")
        assert status == 200
        expected_hash = reference["hash"]

        status, result = verify(expected_hash)
        assert status == 200 and result["matches"] is True
        assert result["computed_hash"] == expected_hash

        isolated_compose("restart", "shard-2")
        wait_for_all_shards()
        status, result = verify(expected_hash)
        assert status == 200 and result["matches"] is True
        assert result["computed_hash"] == expected_hash

        isolated_compose("restart", "coordinator")
        wait_for_all_shards()
        status, result = verify(expected_hash)
        assert status == 200 and result["matches"] is True
        assert result["computed_hash"] == expected_hash

        incorrect_hash = "0" * 64 if expected_hash != "0" * 64 else "1" * 64
        status, result = verify(incorrect_hash)
        assert status == 200 and result["matches"] is False
        assert result["expected_hash"] == incorrect_hash
        assert result["computed_hash"] == expected_hash

        isolated_compose("stop", "shard-3")
        shard_stopped = True
        status, result = verify(expected_hash)
        assert status == 503
        assert "detail" in result
    finally:
        if shard_stopped:
            isolated_compose("start", "shard-3", check=False)
            wait_for_all_shards()
        # The session and all writes belong only to this fresh disposable project.
        # If a preceding assertion interrupted a restart, runner-level Compose
        # cleanup still removes these isolated volumes.
        try:
            browser_json(browser, f"{COORDINATOR_URL}/clear", "DELETE")
        except (URLError, TimeoutError, OSError):
            pass
