# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import os
import socket
import time
from pathlib import Path

from blender_cli import cli, diagnostics
from blender_cli.bridge import create_app
from blender_cli.upstream import UpstreamPool


def _dead_pid() -> int:
    pid = 2_000_000
    while diagnostics.is_pid_alive(pid):
        pid += 1
    return pid


def _write_status(directory: Path, pid: int, **fields) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    data = {
        "pid": pid,
        "blender_pid": pid,
        "port": 19876,
        "running": False,
        "listening": False,
        "user_stopped": False,
        "auto_start": True,
        "last_error": "",
        "updated_at": time.time(),
    }
    data.update(fields)
    path = directory / f"addon-{pid}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_summarize_user_stopped_bind_failure_dead_pid_and_port_mismatch(tmp_path):
    sdir = tmp_path / "state"
    port = 19876
    dead = _dead_pid()

    _write_status(sdir, os.getpid(), port=port, user_stopped=True, last_stop_reason="user_stop")
    d = diagnostics.summarize_target(port=port, state_dir=sdir, probe_tcp=False)
    assert d["code"] == "USER_STOPPED"
    assert "bpy.ops.blender_cli.start_server()" in d["console_code"]

    _write_status(
        sdir,
        os.getpid(),
        port=port,
        attempts=3,
        next_retry_in_sec=2.0,
        last_error="Blender CLI Bridge: failed to listen on 127.0.0.1:19876: [Errno 98] Address already in use",
    )
    d = diagnostics.summarize_target(port=port, state_dir=sdir, probe_tcp=False)
    assert d["code"] == "BIND_PORT_IN_USE"
    assert "Address already in use" in d["message"]
    assert "2s 后自动重试" in d["message"]

    # Dead process status file must be ignored.
    _write_status(sdir, dead, port=port, last_error="stale error from dead process")
    # Make sure the live entry is removed so only dead file remains.
    (sdir / f"addon-{os.getpid()}.json").unlink()
    d = diagnostics.summarize_target(port=port, state_dir=sdir, probe_tcp=False)
    assert d["code"] == "BLENDER_NOT_RUNNING"
    assert all("stale error" not in str(x) for x in [d["message"]])

    # Live status on a different port -> PORT_MISMATCH with exact reconnect command.
    other_port = port + 101
    _write_status(sdir, os.getpid(), port=other_port, running=True, listening=True)
    d = diagnostics.summarize_target(port=port, state_dir=sdir, probe_tcp=False)
    assert d["code"] == "PORT_MISMATCH"
    assert f"--blender-port {other_port}" in d["next_command"]


def test_summarize_live_tcp_server_status_and_doctor_json_cache(tmp_path, monkeypatch, capsys):
    sdir = tmp_path / "state"
    port = 19876

    def fake_send(host, p, cmd_type, params=None, timeout=0.3):
        if cmd_type == "ping":
            return {"reachable": True, "protocol_match": True, "ok": True, "result": {"pong": True}}
        if cmd_type == "server_status":
            return {
                "reachable": True,
                "protocol_match": True,
                "ok": True,
                "result": {
                    "pid": os.getpid(),
                    "blender_pid": os.getpid(),
                    "port": port,
                    "running": False,
                    "listening": False,
                    "user_stopped": False,
                    "last_error": "in-memory bind error details",
                    "attempts": 2,
                    "recent_errors": [{"time": time.time(), "error": "in-memory bind error details"}],
                },
            }
        return {"reachable": False, "error": "unexpected"}

    monkeypatch.setattr(diagnostics, "send_addon_command", fake_send)
    d = diagnostics.summarize_target(port=port, state_dir=sdir, probe_tcp=True)
    assert d["live_query"] is True
    assert "in-memory bind error details" in d["message"]

    # doctor --json works without bridge running and caches snapshot inside project state dir.
    monkeypatch.setenv("BLENDER_CLI_STATE_DIR", str(sdir))
    assert cli.main(["doctor", "--json", "--blender-port", str(port)]) == 3
    out = capsys.readouterr().out
    body = json.loads(out)
    assert body["ok"] is False
    assert body["diagnosis"]["code"] == "START_FAILED"
    assert "in-memory bind error details" in json.dumps(body)
    assert (sdir / f"addon-{os.getpid()}.json").is_file(), "doctor must cache status inside project state_dir"


def test_bridge_status_and_unreachable_502_carry_addon_last_error(tmp_path):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        closed_port = s.getsockname()[1]

    sdir = tmp_path / "proj-state"
    _write_status(
        sdir,
        os.getpid(),
        port=closed_port,
        last_error="bind failed: [Errno 98] Address already in use",
        attempts=2,
    )
    pool = UpstreamPool(default_blender=("127.0.0.1", closed_port), default_timeout=1.0)
    app = create_app(
        pool=pool,
        token="tok",
        blender_host="127.0.0.1",
        blender_port=closed_port,
        state_dir=str(sdir),
    )
    client = app.test_client()
    try:
        t0 = time.perf_counter()
        st = client.get("/v1/status?probe=1", headers={"Authorization": "Bearer tok"})
        assert time.perf_counter() - t0 < 0.5
        assert st.status_code == 200
        ups = [u for u in st.get_json()["upstreams"] if u["port"] == closed_port]
        assert ups and ups[0]["state"] == "unreachable"
        assert ups[0]["diagnostics"]["code"] == "BIND_PORT_IN_USE"

        ex = client.post(
            "/v1/exec",
            json={"code": "print(1)"},
            headers={"Authorization": "Bearer tok"},
        )
        assert ex.status_code == 502
        body = ex.get_json()
        assert body["error"]["code"] == "BLENDER_UNREACHABLE"
        assert body["diagnostics"]["code"] == "BIND_PORT_IN_USE"
        assert "Address already in use" in body["error"]["hint"]

        # CLI renders last_error and actionable command on stderr for unreachable errors.
        rc = cli._report_error(object(), body, 3, status_code=502)
        assert rc == 3
    finally:
        pool.close_all()


def test_addon_static_no_outside_status_paths_and_retry_present():
    src = (
        Path(__file__).resolve().parent.parent
        / "src"
        / "blender_cli"
        / "addon_pkg"
        / "blender_cli_addon.py"
    ).read_text(encoding="utf-8")
    compile(src, str(src), "exec")
    assert '".local"' not in src and '".config"' not in src, "addon must not hardcode writes outside project"
    assert "RETRY_INTERVAL_SEC" in src and "MAX_RETRY_ATTEMPTS" in src
    assert '"server_status": self._cmd_server_status' in src
    assert "STATE_POINTER_FILENAME" in src and "BLENDER_CLI_STATE_DIR" in src
    assert "next_retry_in_sec" in src
