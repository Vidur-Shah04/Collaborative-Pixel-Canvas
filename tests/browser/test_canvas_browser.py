"""Browser checks against a disposable running Compose stack."""

import subprocess
import os
import json
import uuid
from urllib.parse import urlsplit

import pytest
sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright


pytestmark = [pytest.mark.browser, pytest.mark.skipif(
    os.getenv("RUN_BROWSER_INTEGRATION") != "1", reason="browser tests are opt-in"
)]
COORDINATOR_URL = os.getenv("COORDINATOR_URL", "http://localhost:8000").rstrip("/")


def compose(*args):
    subprocess.run(["docker", "compose", *args], check=True, capture_output=True)


@pytest.fixture
def page():
    project_name = os.getenv("COMPOSE_PROJECT_NAME", "")
    if not project_name.startswith("canvas-timelapse-"):
        pytest.fail("browser tests require a uniquely named disposable Compose project")
    try:
        result = subprocess.run(
            ["docker", "compose", "ps", "-q", "coordinator"],
            check=True, capture_output=True, text=True,
        )
        container_ids = result.stdout.splitlines()
        if len(container_ids) != 1:
            pytest.fail("disposable Compose project must have exactly one coordinator")
        inspected = subprocess.run(
            ["docker", "inspect", container_ids[0]],
            check=True, capture_output=True, text=True,
        )
        coordinator = json.loads(inspected.stdout)[0]
    except (OSError, subprocess.CalledProcessError, IndexError, json.JSONDecodeError) as exc:
        pytest.fail(f"could not verify the disposable Compose coordinator: {exc}")
    labels = coordinator["Config"].get("Labels") or {}
    if labels.get("com.docker.compose.project") != project_name:
        pytest.fail("coordinator container does not belong to the requested disposable project")
    bindings = (coordinator.get("NetworkSettings", {}).get("Ports") or {}).get("8000/tcp") or []
    parsed_url = urlsplit(COORDINATOR_URL)
    expected_port = str(parsed_url.port or (443 if parsed_url.scheme == "https" else 80))
    if not any(binding.get("HostPort") == expected_port for binding in bindings):
        pytest.fail(f"disposable coordinator must be published on port {expected_port}")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context()
        page = context.new_page()
        page.goto(f"{COORDINATOR_URL}/")
        page.locator("#clear:enabled").wait_for(timeout=20000)
        yield page
        browser.close()


def draw(page, x, y, color, operation_id=None):
    body = {"x": x, "y": y, "color": color}
    if operation_id is not None:
        body["operation_id"] = operation_id
    result = page.evaluate("""async ({x, y, color, operation_id}) => {
        const response = await fetch('/draw', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({x, y, color, operation_id})
        });
        return {status: response.status, body: await response.json()};
    }""", body)
    assert result["status"] == 200, result


def color_at(page, x, y):
    return page.locator("canvas").evaluate(
        "(canvas, point) => Array.from(canvas.getContext('2d').getImageData(point.x, point.y, 1, 1).data)",
        {"x": x, "y": y},
    )[:3]


def test_adjacent_pixels_and_clear_at_zoom(page):
    draw(page, 25, 0, "#ff0000")
    draw(page, 26, 0, "#0000ff")
    page.wait_for_function("""() => {
        const c = document.querySelector('canvas').getContext('2d');
        return c.getImageData(25, 0, 1, 1).data[0] === 255 &&
               c.getImageData(26, 0, 1, 1).data[2] === 255;
    }""")
    page.locator("#zoom").fill("4")
    assert color_at(page, 25, 0) == [255, 0, 0]
    assert color_at(page, 26, 0) == [0, 0, 255]
    page.reload()
    page.locator("#clear:enabled").wait_for(timeout=20000)
    assert color_at(page, 25, 0) == [255, 0, 0]
    assert color_at(page, 26, 0) == [0, 0, 255]
    page.locator("#clear").click()
    page.wait_for_function("""() => {
        const c = document.querySelector('canvas').getContext('2d');
        return c.getImageData(25, 0, 1, 1).data[0] === 255 &&
               c.getImageData(26, 0, 1, 1).data[2] === 255 &&
               c.getImageData(26, 0, 1, 1).data[0] === 255;
    }""")
    assert color_at(page, 25, 0) == [255, 255, 255]
    assert color_at(page, 26, 0) == [255, 255, 255]


def test_scaled_canvas_pointer_draws_the_selected_logical_pixel(page):
    state = page.evaluate("""async () => {
        const response = await fetch('/state');
        return {status: response.status, body: await response.json()};
    }""")
    assert state["status"] == 200, state
    page.locator("#zoom").fill("4")
    page.locator("#color").evaluate("""input => {
        input.value = '#12ab34';
        input.dispatchEvent(new Event('input', {bubbles: true}));
    }""")
    canvas = page.locator("#canvas")
    canvas.scroll_into_view_if_needed()
    geometry = canvas.evaluate("""canvas => {
        const rect = canvas.getBoundingClientRect();
        return {
            left: rect.left, top: rect.top, width: rect.width, height: rect.height,
            viewportWidth: window.innerWidth, viewportHeight: window.innerHeight
        };
    }""")
    visible_x = [
        x for x in range(1000)
        if 8 <= geometry["left"] + (x + 0.5) * geometry["width"] / 1000
        < geometry["viewportWidth"] - 8
    ]
    visible_y = [
        y for y in range(1000)
        if 8 <= geometry["top"] + (y + 0.5) * geometry["height"] / 1000
        < geometry["viewportHeight"] - 8
    ]
    coordinate = next(
        ((x, y) for y in visible_y for x in visible_x
         if f"{x},{y}" not in state["body"]["pixels"]),
        None,
    )
    assert coordinate is not None, "no free canvas pixel is currently visible"
    x, y = coordinate
    point = {
        "x": geometry["left"] + (x + 0.5) * geometry["width"] / 1000,
        "y": geometry["top"] + (y + 0.5) * geometry["height"] / 1000,
    }
    assert canvas.evaluate(
        "(canvas, point) => document.elementFromPoint(point.x, point.y) === canvas",
        point,
    ), f"canvas pixel is obscured at {point}"
    try:
        with page.expect_response(
            lambda response: response.url.endswith("/draw")
            and response.request.method == "POST"
        ) as draw_response:
            page.mouse.click(point["x"], point["y"])
        response = draw_response.value
        assert response.status == 200
        result = response.json()
        assert (result["x"], result["y"], result["color"]) == (x, y, "#12AB34")
        refreshed = page.evaluate("""async () => {
            const response = await fetch('/state');
            return {status: response.status, body: await response.json()};
        }""")
        assert refreshed["status"] == 200, refreshed
        assert refreshed["body"]["pixels"][f"{x},{y}"] == "#12AB34"
    finally:
        page.evaluate("fetch('/clear', {method: 'DELETE'})")


def test_reconnect_restores_authoritative_canvas(page):
    draw(page, 25, 1, "#00ff00")
    try:
        compose("restart", "coordinator")
        page.locator("#clear:disabled").wait_for(timeout=20000)
        page.locator("#clear:enabled").wait_for(timeout=30000)
        assert color_at(page, 25, 1) == [0, 255, 0]
    finally:
        # Cleanup is a server request so a transient WebSocket reconnect does
        # not mask the recovery assertion with a disabled-button timeout.
        page.evaluate("fetch('/clear', {method: 'DELETE'})")


def test_offline_browser_resynchronizes_after_missed_clear_and_draw(page):
    websocket_connections = []
    snapshots = []

    def inspect_websocket(websocket):
        websocket_connections.append(websocket)

        def inspect_frame(payload):
            if isinstance(payload, bytes):
                payload = payload.decode("utf-8")
            try:
                message = json.loads(payload)
            except (TypeError, json.JSONDecodeError):
                return
            if message.get("type") == "state":
                snapshots.append({"pixels": message["pixels"], "positions": message["positions"]})

        websocket.on("framereceived", inspect_frame)

    page.on("websocket", inspect_websocket)
    page.reload()
    page.locator("#clear:enabled").wait_for(timeout=20000)
    assert websocket_connections and snapshots
    draw(page, 25, 2, "#00ff00")
    page.wait_for_function("""() => {
        const data = document.querySelector('canvas').getContext('2d').getImageData(25, 2, 1, 1).data;
        return data[1] === 255 && data[0] === 0;
    }""")
    network = page.context.new_cdp_session(page)
    network.send("Network.enable")
    network.send("Network.emulateNetworkConditions", {
        "offline": True, "latency": 0, "downloadThroughput": 0, "uploadThroughput": 0,
    })
    peer = page.context.new_page()
    peer.goto(f"{COORDINATOR_URL}/")
    peer.locator("#clear:enabled").wait_for(timeout=20000)
    peer.locator("#clear").click()
    peer.wait_for_function("""() => {
        const data = document.querySelector('canvas').getContext('2d').getImageData(25, 2, 1, 1).data;
        return data[0] === 255 && data[1] === 255 && data[2] === 255;
    }""")
    draw(peer, 26, 2, "#0000ff")
    previous_connection_count = len(websocket_connections)
    previous_snapshot_count = len(snapshots)
    network.send("Network.emulateNetworkConditions", {
        "offline": False, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1,
    })
    # CDP offline emulation does not guarantee an open WebSocket is closed.
    # Reload after restoring connectivity to force a new WebSocket and snapshot.
    page.reload()
    page.locator("#clear:enabled").wait_for(timeout=20000)
    assert len(websocket_connections) > previous_connection_count
    assert len(snapshots) > previous_snapshot_count
    new_snapshot = snapshots[-1]
    assert new_snapshot["pixels"].get("25,2", "#ffffff") == "#ffffff", new_snapshot
    assert new_snapshot["pixels"].get("26,2") == "#0000FF", new_snapshot
    assert color_at(page, 25, 2) == [255, 255, 255]
    assert color_at(page, 26, 2) == [0, 0, 255]
    peer.close()
    network.detach()


def test_duplicate_clear_event_does_not_erase_a_later_draw(page):
    page.add_init_script("""(() => {
        const add = WebSocket.prototype.addEventListener;
        WebSocket.prototype.addEventListener = function(type, listener, options) {
            if (type !== 'message') return add.call(this, type, listener, options);
            const socket = this;
            return add.call(this, type, (event) => {
                listener.call(socket, event);
                try {
                    if (JSON.parse(event.data).type === 'clear') {
                        setTimeout(() => listener.call(socket, event), 500);
                    }
                } catch (_) {}
            }, options);
        };
    })();""")
    page.reload()
    page.locator("#clear:enabled").wait_for(timeout=20000)
    draw(page, 27, 3, "#ff0000")
    page.locator("#clear").click()
    page.wait_for_function("""() => {
        const d = document.querySelector('canvas').getContext('2d').getImageData(27, 3, 1, 1).data;
        return d[0] === 255 && d[1] === 255 && d[2] === 255;
    }""")
    draw(page, 27, 3, "#0000ff")
    page.wait_for_function("""() => {
        const d = document.querySelector('canvas').getContext('2d').getImageData(27, 3, 1, 1).data;
        return d[0] === 0 && d[1] === 0 && d[2] === 255;
    }""")
    page.wait_for_timeout(700)
    assert color_at(page, 27, 3) == [0, 0, 255]


def test_sequence_gap_forces_snapshot_resynchronization(page):
    page.add_init_script("""(() => {
        const add = WebSocket.prototype.addEventListener;
        let dropped = false;
        WebSocket.prototype.addEventListener = function(type, listener, options) {
            if (type !== 'message') return add.call(this, type, listener, options);
            const socket = this;
            return add.call(this, type, (event) => {
                try {
                    const message = JSON.parse(event.data);
                    if (!dropped && message.type === 'draw') { dropped = true; return; }
                } catch (_) {}
                listener.call(socket, event);
            }, options);
        };
    })();""")
    page.reload()
    page.locator("#clear:enabled").wait_for(timeout=20000)
    draw(page, 28, 4, "#ff0000")
    draw(page, 29, 4, "#0000ff")
    page.wait_for_function("""() => {
        const c = document.querySelector('canvas').getContext('2d');
        const red = c.getImageData(28, 4, 1, 1).data;
        const blue = c.getImageData(29, 4, 1, 1).data;
        return red[0] === 255 && red[1] === 0 && blue[2] === 255 && blue[0] === 0;
    }""", timeout=30000)
    assert color_at(page, 28, 4) == [255, 0, 0]
    assert color_at(page, 29, 4) == [0, 0, 255]


def test_partial_clear_reports_error_and_recovers(page):
    draw(page, 0, 0, "#ff0000")
    try:
        compose("stop", "shard-2")
        with page.expect_response(lambda response: response.url.endswith("/clear")) as clear_response:
            page.locator("#clear").click()
        assert clear_response.value.status == 503
        page.locator("#clear:disabled").wait_for()
    finally:
        compose("start", "shard-2")
    page.wait_for_function("""() => {
        const p = document.querySelector('canvas').getContext('2d').getImageData(0, 0, 1, 1).data;
        return p[0] === 255 && p[1] === 255 && p[2] === 255;
    }""", timeout=30000)


@pytest.mark.skipif(not os.getenv("ADMIN_TOKEN"), reason="timelapse browser test requires ADMIN_TOKEN")
def test_timelapse_renders_global_positions_and_playback_controls(page):
    token = os.environ["ADMIN_TOKEN"]
    run_id = uuid.uuid4().hex
    checkpoint_id = f"browser-timelapse-{run_id}"
    operation_ids = {
        "first": f"{run_id}-draw-first",
        "second": f"{run_id}-draw-second",
        "clear": f"{run_id}-clear",
        "undo": f"{run_id}-undo",
    }

    def admin_request(path, method="GET", body=None):
        return page.evaluate("""async ({path, method, body, token}) => {
            const headers = {'X-Admin-Token': token};
            if (body !== null) headers['Content-Type'] = 'application/json';
            const response = await fetch(path, {
                method, headers, body: body === null ? undefined : JSON.stringify(body)
            });
            return {status: response.status, body: await response.json()};
        }""", {"path": path, "method": method, "body": body, "token": token})

    checkpoint = admin_request(
        "/admin/checkpoints", "POST", {"checkpoint_id": checkpoint_id}
    )
    assert checkpoint["status"] == 200, checkpoint

    state = page.evaluate("""async () => {
        const response = await fetch('/state');
        return {status: response.status, body: await response.json()};
    }""")
    assert state["status"] == 200, state
    occupied = state["body"]["pixels"]
    first = next(
        ((x, y) for y in range(25) for x in range(25) if f"{x},{y}" not in occupied),
        None,
    )
    second = next(
        ((x, y) for y in range(25) for x in range(25, 50)
         if f"{x},{y}" not in occupied),
        None,
    )
    assert first is not None and second is not None, "no free pixels in the first two tiles"

    changed_canvas = False
    try:
        changed_canvas = True
        draw(page, *first, "#FF0000", operation_ids["first"])
        draw(page, *second, "#0000FF", operation_ids["second"])
        cleared = page.evaluate("""async ({operationId}) => {
            const response = await fetch('/clear', {
                method: 'DELETE', headers: {'X-Operation-ID': operationId}
            });
            return {status: response.status, body: await response.json()};
        }""", {"operationId": operation_ids["clear"]})
        assert cleared["status"] == 200, cleared
        undone = page.evaluate("""async ({operationId}) => {
            const response = await fetch('/undo', {
                method: 'POST', headers: {'X-Operation-ID': operationId}
            });
            return {status: response.status, body: await response.json()};
        }""", {"operationId": operation_ids["undo"]})
        assert undone["status"] == 200, undone

        history = admin_request(f"/admin/history?after_position={checkpoint['body']['commit_position']}")
        assert history["status"] == 200, history
        events = {event["operation_id"]: event for event in history["body"]["events"]}
        assert all(operation_id in events for operation_id in operation_ids.values()), events
        positions = [
            events[operation_ids[name]]["commit_position"]
            for name in ("first", "second", "clear", "undo")
        ]
        assert positions == sorted(set(positions)), positions

        first_cursors = {
            cursor["tile_id"]: cursor["sequence"]
            for cursor in events[operation_ids["first"]]["positions"]
        }
        second_cursors = {
            cursor["tile_id"]: cursor["sequence"]
            for cursor in events[operation_ids["second"]]["positions"]
        }
        clear_cursors = {
            cursor["tile_id"]: cursor["sequence"]
            for cursor in events[operation_ids["clear"]]["positions"]
        }
        undo_cursors = {
            cursor["tile_id"]: cursor["sequence"]
            for cursor in events[operation_ids["undo"]]["positions"]
        }
        assert len(first_cursors) == len(second_cursors) == 1
        assert set(clear_cursors) == set(first_cursors) | set(second_cursors)
        assert set(undo_cursors) == set(clear_cursors)
        draw_cursors = first_cursors | second_cursors
        assert all(clear_cursors[tile] > draw_cursors[tile] for tile in clear_cursors)
        assert all(undo_cursors[tile] > clear_cursors[tile]
                   for tile in clear_cursors)

        live_hash = page.evaluate("""async () => {
            const response = await fetch('/hash');
            return {status: response.status, body: await response.json()};
        }""")
        assert live_hash["status"] == 200, live_hash
        verification = admin_request("/admin/history/verify", "POST", {
            "checkpoint_id": checkpoint_id,
            "through_position": positions[-1],
            "expected_hash": live_hash["body"]["hash"],
        })
        assert verification["status"] == 200, verification
        assert verification["body"]["matches_live"]
        assert verification["body"]["matches_expected"]

        page.goto(f"{COORDINATOR_URL}/admin/timelapse")
        page.locator("#token").fill(token)
        page.locator("#load").click()
        page.wait_for_function(
            "(id) => Array.from(document.querySelector('#checkpoint').options)"
            ".some(option => option.value === id)",
            arg=checkpoint_id,
        )
        page.locator("#position:enabled").wait_for(timeout=20000)
        page.locator("#checkpoint").select_option(value=checkpoint_id)
        page.locator("#position:enabled").wait_for(timeout=20000)

        def show_frame(position):
            page.locator("#position").evaluate(
                """(slider, value) => {
                    slider.value = String(value);
                    slider.dispatchEvent(new Event('input', {bubbles: true}));
                    slider.dispatchEvent(new Event('change', {bubbles: true}));
                }""",
                position,
            )
            page.wait_for_function(
                "(position) => document.querySelector('#position-label').textContent"
                ".startsWith(`${position} ·`)",
                arg=position,
            )
            assert f"Position {position} is coordinator-global." in page.locator("#status").text_content()

        def frame_pixel(point):
            return page.locator("#frame").evaluate(
                """(canvas, point) => Array.from(
                    canvas.getContext('2d').getImageData(point.x, point.y, 1, 1).data
                )""",
                {"x": point[0], "y": point[1]},
            )

        show_frame(positions[0])
        play = page.locator("#play")
        play.click()
        page.wait_for_function("document.querySelector('#play').textContent === 'Pause'")
        play.click()
        page.wait_for_function("document.querySelector('#play').textContent === 'Play'")
        assert frame_pixel(first) == [255, 0, 0, 255]
        assert frame_pixel(second)[3] == 0

        show_frame(positions[1])
        assert frame_pixel(first) == [255, 0, 0, 255]
        assert frame_pixel(second) == [0, 0, 255, 255]
        show_frame(positions[2])
        assert frame_pixel(first)[3] == frame_pixel(second)[3] == 0
        show_frame(positions[3])
        assert frame_pixel(first) == [255, 0, 0, 255]
        assert frame_pixel(second) == [0, 0, 255, 255]
        label = page.locator("#position-label").text_content()
        assert label.startswith(f"{positions[-1]} ·")
        assert label.endswith(verification["body"]["replayed_hash"])
    finally:
        if changed_canvas:
            cleanup = page.evaluate("""async () => {
                const response = await fetch('/clear', {method: 'DELETE'});
                return {status: response.status, body: await response.json()};
            }""")
            assert cleanup["status"] == 200, cleanup


@pytest.mark.skipif(not os.getenv("ADMIN_TOKEN"), reason="fault dashboard test requires ADMIN_TOKEN")
def test_fault_dashboard_requires_admin_auth_and_shows_live_status(page):
    page.goto(f"{COORDINATOR_URL}/admin/fault-demo")
    page.locator("#refresh").click()
    page.wait_for_function(
        "document.querySelector('#status').textContent === 'admin token required'"
    )

    page.locator("#token").fill(os.environ["ADMIN_TOKEN"])
    page.locator("#refresh").click()
    page.wait_for_function(
        "document.querySelector('#status').textContent === 'Live API status refreshed.'",
        timeout=20000,
    )
    live_status = page.locator("#shards").text_content()
    assert '"service": "coordinator"' in live_status
    assert '"shard_id": "shard-1"' in live_status
    assert '"status": "healthy"' in live_status

    page.goto(f"{COORDINATOR_URL}/")
    draw(page, 8, 8, "#abcdef")
    page.goto(f"{COORDINATOR_URL}/admin/fault-demo")
    page.locator("#token").fill(os.environ["ADMIN_TOKEN"])
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator("#clear-canvas").click()
    page.wait_for_function(
        "document.querySelector('#status').textContent === 'Cleared 1 pixels from the shared canvas.'",
        timeout=20000,
    )


def test_all_pages_fit_common_laptop_and_mobile_widths_without_script_errors(page):
    page_errors = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    routes = ("/", "/admin/timelapse", "/admin/fault-demo")
    for width in (1280, 390):
        page.set_viewport_size({"width": width, "height": 800})
        for route in routes:
            page.goto(f"{COORDINATOR_URL}{route}")
            if route == "/":
                page.locator("#clear:enabled").wait_for(timeout=20000)
            assert page.evaluate(
                "() => document.documentElement.scrollWidth <= window.innerWidth"
            ), f"horizontal overflow at {width}px on {route}"
    assert page_errors == []
