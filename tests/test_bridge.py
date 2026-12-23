# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import socket
import threading
import time

import pytest

from blender_cli.bridge import create_app
from blender_cli.upstream import UpstreamPool
from fake_addon import FakeAddon, Reply

TOKEN = "test-token-123"


@pytest.fixture
def bridge_env():
    fake = FakeAddon()
    pool = UpstreamPool(default_blender=fake.addr, default_timeout=2.0, max_timeout=10.0)
    app = create_app(
        pool=pool,
        token=TOKEN,
        name="default",
        blender_host="127.0.0.1",
        blender_port=fake.port,
        started_at=12345.0,
    )
    app.config["TESTING"] = True
    yield app.test_client(), pool, fake
    pool.close_all()
    fake.close()


def auth_headers(**extra):
    headers = {"Authorization": f"Bearer {TOKEN}"}
    headers.update(extra)
    return headers


def test_healthz_public_and_auth_and_origin(bridge_env):
    client, pool, fake = bridge_env
    start = time.perf_counter()
    resp = client.get("/healthz")
    assert time.perf_counter() - start < 0.2
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["ok"] is True
    assert body["service"] == "blender-cli-server"
    assert body["name"] == "default"
    assert "version" in body
    assert "token" not in body
    assert fake.received_count() == 0
    assert pool._conns == {}

    assert client.get("/v1/status").status_code == 401
    assert client.get("/v1/status").get_json()["error"]["code"] == "UNAUTHORIZED"
    assert (
        client.get("/v1/status", headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )
    evil = client.get("/v1/status", headers=auth_headers(Origin="https://evil.example"))
    assert evil.status_code == 403
    assert evil.get_json()["error"]["code"] == "FORBIDDEN"
    assert client.get("/v1/status", headers={"Origin": "https://evil.example"}).status_code == 403
    rebinding = client.get("/v1/status", headers=auth_headers(Origin="http://127.0.0.1.evil.example"))
    assert rebinding.status_code == 403

    ok = client.get(
        "/v1/status?probe=0",
        headers=auth_headers(Origin="http://localhost:3000"),
    )
    assert ok.status_code == 200
    assert "Access-Control-Allow-Origin" not in ok.headers

    # Unicode in token header must not raise TypeError in hmac.compare_digest.
    unicode_hdr = client.get("/v1/status", headers={"Authorization": "Bearer 密码"})
    assert unicode_hdr.status_code == 401


def test_exec_success_failure_truncation_and_bad_requests(bridge_env):
    client, pool, fake = bridge_env
    ok = client.post("/v1/exec", json={"code": "print(1)"}, headers=auth_headers())
    assert ok.status_code == 200
    body = ok.get_json()
    assert body["ok"] is True
    assert isinstance(body["elapsed_ms"], int)
    assert body["result"]["success"] is True
    assert body["result"]["stdout"].startswith("ran:")
    assert "truncated" not in body["result"]

    failed = client.post("/v1/exec", json={"code": "x\nraise RuntimeError()"}, headers=auth_headers())
    assert failed.status_code == 200
    fr = failed.get_json()["result"]
    assert fr["success"] is False
    assert fr["stdout"] == "before error\n"
    assert fr["exception"]["type"] == "RuntimeError"
    assert "<blender-cli>" in fr["exception"]["traceback"]

    def long_output(cmd_type, params):
        return {
            "success": False,
            "stdout": "a" * 500,
            "stderr": "b" * 400,
            "exception": {"type": "ValueError", "message": "m", "traceback": "t" * 600},
        }

    fake.handler = long_output
    clipped = client.post(
        "/v1/exec",
        json={"code": "print(1)", "max_output_chars": 10},  # clamped to minimum 100
        headers=auth_headers(),
    ).get_json()["result"]
    assert clipped["truncated"] is True
    assert clipped["stdout"].startswith("a" * 100)
    assert "[truncated: 500 chars total]" in clipped["stdout"]
    assert "[truncated: 400 chars total]" in clipped["stderr"]
    assert "[truncated: 600 chars total]" in clipped["exception"]["traceback"]

    bad_payloads = [
        {},
        {"code": ""},
        {"code": "   "},
        {"code": 123},
        {"code": "print(1)", "timeout": -1},
        {"code": "print(1)", "timeout": "abc"},
        {"code": "print(1)", "no_wait": "yes"},
        {"code": "print(1)", "max_output_chars": "many"},
        {"code": "print(1)", "blender_port": 0},
        {"code": "print(1)", "blender_host": ""},
    ]
    for payload in bad_payloads:
        resp = client.post("/v1/exec", json=payload, headers=auth_headers())
        assert resp.status_code == 400, payload
        assert resp.get_json()["error"]["code"] == "BAD_REQUEST"

    raw_bad = client.post(
        "/v1/exec", data="{not json", content_type="application/json", headers=auth_headers()
    )
    assert raw_bad.status_code == 400
    assert raw_bad.get_json()["error"]["code"] == "BAD_REQUEST"


def test_status_nonblocking_busy_and_no_wait_and_lock_wait(bridge_env):
    app_client, pool, fake = bridge_env
    base_handler = fake._default_handler
    started = threading.Event()

    def slow_handler(cmd_type, params):
        if cmd_type == "execute" and params.get("code") == "slow":
            started.set()
            return Reply(
                result={"success": True, "stdout": "", "stderr": "", "exception": None},
                delay=5.0,
            )
        return base_handler(cmd_type, params)

    fake.handler = slow_handler
    bg_result = {}

    def run_slow():
        c = app_client.application.test_client()
        bg_result["resp"] = c.post(
            "/v1/exec", json={"code": "slow", "timeout": 10}, headers=auth_headers()
        )

    thread = threading.Thread(target=run_slow)
    thread.start()
    assert started.wait(2.0)

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        with pool._pool_lock:
            conns = list(pool._conns.values())
        if conns and conns[0].in_flight and conns[0].in_flight["type"] == "execute":
            break
        time.sleep(0.005)
    else:
        pytest.fail("background execute did not become in-flight")

    t0 = time.perf_counter()
    status = app_client.get("/v1/status?probe=1", headers=auth_headers())
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.5, f"status blocked for {elapsed:.3f}s"
    assert status.status_code == 200
    sbody = status.get_json()
    assert sbody["ok"] is True
    assert sbody["bridge"]["name"] == "default"
    assert sbody["bridge"]["blender_port"] == fake.port
    matching = [u for u in sbody["upstreams"] if u["port"] == fake.port]
    assert len(matching) == 1
    up = matching[0]
    assert up["state"] == "busy"
    assert up["busy"] is True
    assert up["in_flight"]["type"] == "execute"
    assert "elapsed_sec" in up["in_flight"]

    busy = app_client.post(
        "/v1/exec",
        json={"code": "print(2)", "no_wait": True},
        headers=auth_headers(),
    )
    assert busy.status_code == 409
    assert busy.get_json()["error"]["code"] == "UPSTREAM_BUSY"
    assert busy.get_json()["in_flight"]["type"] == "execute"

    wait_busy = app_client.post(
        "/v1/exec",
        json={"code": "print(3)", "timeout": 0.05},
        headers=auth_headers(),
    )
    assert wait_busy.status_code == 409
    assert wait_busy.get_json()["error"]["code"] == "UPSTREAM_BUSY"

    pool.close_all()
    thread.join(timeout=3.0)
    assert not thread.is_alive()


def test_timeout_maps_504_and_subsequent_request_succeeds(bridge_env):
    client, pool, fake = bridge_env
    base_handler = fake._default_handler
    calls = {"slow": 0}

    def handler(cmd_type, params):
        if cmd_type == "execute" and params.get("code") == "slow_timeout":
            calls["slow"] += 1
            return Reply(
                result={"success": True, "stdout": "late", "stderr": "", "exception": None},
                delay=1.0,
            )
        return base_handler(cmd_type, params)

    fake.handler = handler
    resp = client.post(
        "/v1/exec", json={"code": "slow_timeout", "timeout": 0.15}, headers=auth_headers()
    )
    assert resp.status_code == 504
    err = resp.get_json()["error"]
    assert err["code"] == "UPSTREAM_TIMEOUT"
    assert "hint" in err

    followup = client.post(
        "/v1/exec", json={"code": "print(42)", "timeout": 2}, headers=auth_headers()
    )
    assert followup.status_code == 200
    assert followup.get_json()["result"]["success"] is True
    assert calls["slow"] == 1


def test_unreachable_blender_maps_502_with_hint():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    pool = UpstreamPool(default_blender=("127.0.0.1", port), default_timeout=1.0)
    app = create_app(pool=pool, token=TOKEN, blender_port=port)
    client = app.test_client()
    resp = client.post("/v1/exec", json={"code": "print(1)"}, headers=auth_headers())
    assert resp.status_code == 502
    err = resp.get_json()["error"]
    assert err["code"] == "BLENDER_UNREACHABLE"
    assert "hint" in err and "Blender" in err["hint"]
    pool.close_all()


def test_scene_screenshot_command_routes(bridge_env, tmp_path):
    client, pool, fake = bridge_env
    scene = client.post("/v1/scene", json={"limit": 10, "name_contains": "cu"}, headers=auth_headers())
    assert scene.status_code == 200
    assert scene.get_json()["result"]["objects"][0]["name"] == "Cube"

    assert client.post("/v1/scene", json={"limit": "five"}, headers=auth_headers()).status_code == 400

    rel_png = "relative_shot_test.png"
    shot = client.post(
        "/v1/screenshot",
        json={"filepath": rel_png, "max_size": 1000},
        headers=auth_headers(),
    )
    assert shot.status_code == 200
    req_path = fake.received[-1]["params"]["filepath"]
    assert req_path.startswith("/") and req_path.endswith("relative_shot_test.png")
    assert shot.get_json()["result"]["method"] == "offscreen"

    assert (
        client.post("/v1/screenshot", json={"filepath": "x.jpg"}, headers=auth_headers()).status_code
        == 400
    )
    assert client.post("/v1/screenshot", json={}, headers=auth_headers()).status_code == 400

    called = client.post(
        "/v1/command",
        json={"type": "ping", "params": {}, "timeout": 3},
        headers=auth_headers(),
    )
    assert called.status_code == 200
    assert called.get_json()["result"]["pong"] is True

    for bad_type in ("Ping", "bad-type", "a" * 41, "", 123):
        r = client.post(
            "/v1/command",
            json={"type": bad_type, "params": {}},
            headers=auth_headers(),
        )
        assert r.status_code == 400


def test_internal_error_and_shutdown_delayed_exit():
    class BrokenPool:
        def execute_command(self, *args, **kwargs):
            raise RuntimeError("kaboom-secret-body")

        def snapshot_status(self, probe=False):
            return {"upstreams": []}

        def close_all(self):
            closed.append(True)

    closed = []
    cleaned = []
    exited = threading.Event()
    exit_codes = []

    def fake_exit(code):
        exit_codes.append(code)
        exited.set()

    pool = BrokenPool()
    app = create_app(
        pool=pool,
        token=TOKEN,
        cleanup_callback=lambda: cleaned.append(True),
        exit_fn=fake_exit,
    )
    client = app.test_client()
    internal = client.post("/v1/exec", json={"code": "print(1)"}, headers=auth_headers())
    assert internal.status_code == 500
    body = internal.get_json()
    assert body["ok"] is False
    assert body["error"]["code"] == "BRIDGE_INTERNAL_ERROR"

    t0 = time.perf_counter()
    resp = client.post("/v1/shutdown", json={}, headers=auth_headers())
    elapsed = time.perf_counter() - t0
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True, "shutting_down": True}
    assert elapsed < 0.2
    assert exited.wait(2.0)
    assert exit_codes == [0]
    assert closed == [True]
    assert cleaned == [True]


def test_status_after_timeout_reports_busy_under_half_sec_then_ready():
    fake = FakeAddon()
    base_handler = fake._default_handler
    marks = {}

    def blocking_main_thread(cmd_type, params):
        if cmd_type == "execute" and params.get("code") == "block-main-thread":
            marks["start"] = time.monotonic()
            # Block the consumer thread itself, like a long bpy script on Blender's main thread.
            time.sleep(1.0)
            return {"success": True, "stdout": "finished\n", "stderr": "", "exception": None}
        return base_handler(cmd_type, params)

    fake.handler = blocking_main_thread
    pool = UpstreamPool(default_blender=fake.addr, default_timeout=2.0)
    app = create_app(pool=pool, token=TOKEN, blender_port=fake.port)
    client = app.test_client()
    try:
        timed_out = client.post(
            "/v1/exec", json={"code": "block-main-thread", "timeout": 0.15}, headers=auth_headers()
        )
        assert timed_out.status_code == 504
        assert "start" in marks

        # Blender main thread is still sleeping ~0.85s: status must report busy and return <0.5s.
        t0 = time.perf_counter()
        status1 = client.get("/v1/status?probe=1", headers=auth_headers())
        elapsed1 = time.perf_counter() - t0
        assert elapsed1 < 0.5, f"status took {elapsed1:.3f}s"
        up1 = [u for u in status1.get_json()["upstreams"] if u["port"] == fake.port][0]
        assert up1["state"] == "busy"
        assert up1["busy"] is True
        assert up1["in_flight"]["type"] == "execute"
        assert "elapsed_sec" in up1["in_flight"]
        # no-probe also reflects unresolved main-thread work
        status_np = client.get("/v1/status?probe=0", headers=auth_headers()).get_json()
        up_np = [u for u in status_np["upstreams"] if u["port"] == fake.port][0]
        assert up_np["state"] == "busy"

        # Wait until the simulated main-thread task has completed.
        while time.monotonic() - marks["start"] < 1.2:
            time.sleep(0.05)
        status2 = client.get("/v1/status?probe=1", headers=auth_headers())
        assert status2.status_code == 200
        up2 = [u for u in status2.get_json()["upstreams"] if u["port"] == fake.port][0]
        assert up2["state"] == "ready"
        assert up2["busy"] is False

        assert fake.received_count("execute") == 1, "timed-out execute must never be auto-retried"
    finally:
        pool.close_all()
        fake.close()
