# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from blender_cli import server
from fake_addon import FakeAddon


def _state_payload(name: str, pid: int, port: int = 18976, token: str = "tok-abc") -> dict:
    return {
        "name": name,
        "url": f"http://127.0.0.1:{port}",
        "host": "127.0.0.1",
        "port": port,
        "pid": pid,
        "token": token,
        "blender_host": "127.0.0.1",
        "blender_port": 19876,
        "started_at": time.time(),
    }


def test_state_file_atomic_permissions_and_pid_cleanup():
    state = _state_payload("default", os.getpid())
    path = server.write_state_file("default", state)
    assert path.name == "default.json"
    assert server.read_state_file("default")["token"] == "tok-abc"
    if os.name == "posix":
        assert (path.stat().st_mode & 0o777) == 0o600
        assert (path.parent.stat().st_mode & 0o777) == 0o700

    leftovers = [p for p in path.parent.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []

    # Overwrite replaces the complete file atomically.
    state2 = _state_payload("default", os.getpid(), port=19999, token="tok-new")
    server.write_state_file("default", state2)
    assert server.read_state_file("default")["port"] == 19999
    if os.name == "posix":
        assert (path.stat().st_mode & 0o777) == 0o600

    assert server.cleanup_state_file("default", pid=os.getpid() + 999999) is False
    assert path.exists()
    assert server.cleanup_state_file("default", pid=os.getpid()) is True
    assert not path.exists()

    path.write_text("{broken json", encoding="utf-8")
    assert server.read_state_file("default") is None


def test_state_path_rejects_invalid_names():
    for bad in ("../evil", "a/b", "space name", "", "x" * 41, "中文"):
        with pytest.raises(ValueError):
            server.state_file_path(bad)


@pytest.mark.parametrize(
    "argv",
    [
        ["--name", "bad name"],
        ["--name", "../bad"],
        ["--host", "0.0.0.0"],
        ["--host", "192.168.1.10"],
        ["--port", "70000"],
        ["--blender-port", "0"],
        ["--default-timeout", "0"],
    ],
)
def test_server_arg_validation_exits_2(argv):
    with pytest.raises(SystemExit) as exc_info:
        server.main(argv)
    assert exc_info.value.code == 2


def _wait_for_state(path: Path, timeout: float = 6.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("url") and data.get("token"):
                    return data
            except (OSError, ValueError):
                pass
        time.sleep(0.05)
    raise AssertionError(f"State file {path} was not ready in {timeout}s")


def test_real_server_subprocess_lifecycle_and_signal_cleanup(tmp_path):
    fake = FakeAddon()
    env = dict(os.environ)
    env["XDG_RUNTIME_DIR"] = str(tmp_path / "run")
    # Keep parent environment deterministic: do not let an ambient token mask state-file auth.
    env.pop("BLENDER_BRIDGE_TOKEN", None)
    state_dir = tmp_path / "server-state"
    runtime_state = state_dir / "e2e.json"
    env.pop("BLENDER_CLI_STATE_DIR", None)

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "blender_cli.server",
            "--name",
            "e2e",
            "--port",
            "0",
            "--blender-port",
            str(fake.port),
            "--state-dir",
            str(state_dir),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        state = _wait_for_state(runtime_state)
        assert state["pid"] == proc.pid
        assert state["port"] != 0
        assert state["blender_port"] == fake.port
        if os.name == "posix":
            assert (runtime_state.stat().st_mode & 0o777) == 0o600

        with httpx.Client(trust_env=False, timeout=3.0) as client:
            health = client.get(f"{state['url']}/healthz")
            assert health.status_code == 200
            assert health.json()["name"] == "e2e"

            assert client.get(f"{state['url']}/v1/status?probe=0").status_code == 401

            headers = {"Authorization": f"Bearer {state['token']}"}
            status = client.get(f"{state['url']}/v1/status?probe=1", headers=headers)
            assert status.status_code == 200
            up = [u for u in status.json()["upstreams"] if u["port"] == fake.port][0]
            assert up["state"] == "ready"
            assert up["blender_version"] == "4.5.0"
            assert up["scene_name"] == "Scene"

            ex = client.post(
                f"{state['url']}/v1/exec",
                json={"code": "print(123)"},
                headers=headers,
            )
            assert ex.status_code == 200
            assert ex.json()["result"]["success"] is True

            down = client.post(f"{state['url']}/v1/shutdown", json={}, headers=headers)
            assert down.status_code == 200
            assert down.json()["shutting_down"] is True

        assert proc.wait(timeout=6.0) == 0
        assert not runtime_state.exists()
        _, stderr = proc.communicate(timeout=2.0)
        assert state["token"] not in stderr
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=3.0)
        fake.close()

    # Also verify SIGTERM runs signal cleanup and removes its own state file.
    proc2 = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "blender_cli.server",
            "--name",
            "e2e",
            "--port",
            "0",
            "--blender-port",
            "19876",
            "--state-dir",
            str(state_dir),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        state2 = _wait_for_state(runtime_state)
        assert state2["pid"] == proc2.pid
        if os.name == "posix":
            proc2.send_signal(signal.SIGTERM)
        else:
            proc2.terminate()
        assert proc2.wait(timeout=6.0) == 0
        assert not runtime_state.exists()
        _, stderr2 = proc2.communicate(timeout=2.0)
        assert state2["token"] not in stderr2
    finally:
        if proc2.poll() is None:
            proc2.kill()
            proc2.communicate(timeout=3.0)
