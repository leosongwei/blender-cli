# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import contextlib
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from blender_cli import cli, diagnostics, server
from fake_addon import FakeAddon


def _run_cli_in_env(args: list[str], cwd: Path, env: dict[str, str], timeout: float = 20) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "blender_cli", *args],
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def test_project_local_runtime_dir_reads_never_mkdir_with_broken_xdg(tmp_path, monkeypatch, capsys):
    proj = tmp_path / "proj"
    proj.mkdir()
    bogus_xdg = tmp_path / "not-a-dir-file"
    bogus_xdg.write_text("I am a regular file, so mkdir under me must fail", encoding="utf-8")

    with monkeypatch.context() as m:
        m.delenv("BLENDER_CLI_STATE_DIR", raising=False)
        m.setenv("XDG_RUNTIME_DIR", str(bogus_xdg))
        m.chdir(proj)

        assert server.runtime_dir(create=False) == proj / ".blender_cli"
        assert not (proj / ".blender_cli").exists()

        assert server.read_state_file("default") is None
        assert server.cleanup_state_file("default", pid=os.getpid()) is False
        assert cli.main(["status", "--json"]) == 5
        captured = capsys.readouterr()
        parsed = json.loads(captured.out)
        assert parsed["ok"] is False
        assert "Traceback" not in captured.err and captured.err == ""
        assert not (proj / ".blender_cli").exists()

        assert cli.main(["status"]) == 5
        text_err = capsys.readouterr()
        assert "blender-cli up" in text_err.err and "Traceback" not in text_err.err

        assert cli.main(["logs"]) == 0
        assert cli.main(["down"]) == 0
        assert "bridge stopped" in capsys.readouterr().out
        assert not (proj / ".blender_cli").exists(), "read-only/down commands must not create state dir"

        (proj / ".blender_cli").mkdir()
        sub = proj / "src" / "deep"
        sub.mkdir(parents=True)
        m.chdir(sub)
        assert server.runtime_dir(create=False) == proj / ".blender_cli"


def test_external_cli_up_status_shot_down_without_env_and_without_tmux(tmp_path):
    """Exact report acceptance flow: separate blender-cli processes, no extra env, private XDG."""
    fake = FakeAddon()
    proj = tmp_path / "sandbox-project"
    proj.mkdir()
    bogus_xdg_file = tmp_path / "xdg-is-a-file"
    bogus_xdg_file.write_text("cannot mkdir under me", encoding="utf-8")

    base_env = dict(os.environ)
    base_env.pop("BLENDER_CLI_STATE_DIR", None)
    base_env.pop("BLENDER_BRIDGE_NAME", None)
    base_env["XDG_RUNTIME_DIR"] = str(bogus_xdg_file)
    base_env["TMUX"] = "/nonexistent/tmux/socket,999,1"  # stale tmux env inside private sandbox
    base_env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")

    started_pid = None
    try:
        # Ensure `up` does not require tmux even if tmux binary were unavailable.
        up = _run_cli_in_env(["up", "--blender-port", str(fake.port)], proj, base_env)
        assert up.returncode == 0, f"{up.stdout}\n{up.stderr}"
        assert "bridge started:" in up.stdout

        state_path = proj / ".blender_cli" / "default.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        started_pid = state["pid"]
        assert not (proj / ".blender_cli" / "tmux-socket").exists()
        assert (proj / ".blender_cli" / "default.log").is_file()

        # Different subdirectory and still NO BLENDER_CLI_STATE_DIR env.
        sub = proj / "sub"
        sub.mkdir()
        status = _run_cli_in_env(["status"], sub, base_env)
        assert status.returncode == 0, status.stderr
        assert "blender: ready" in status.stdout
        assert not (sub / ".blender_cli").exists()

        ex = _run_cli_in_env(["exec", "print('hello from blender')"], sub, base_env)
        assert ex.returncode == 0 and "ran:" in ex.stdout

        shot = _run_cli_in_env(["shot"], proj, base_env)
        assert shot.returncode == 0, shot.stderr
        shot_path = Path(shot.stdout.strip().splitlines()[0])
        assert shot_path.parent == proj / ".blender_shots" and shot_path.suffix == ".png"

        doc = _run_cli_in_env(["doctor", "--json"], sub, base_env)
        assert doc.returncode == 0, doc.stderr
        assert json.loads(doc.stdout)["ok"] is True

        down = _run_cli_in_env(["down"], sub, base_env)
        assert down.returncode == 0 and "bridge stopped" in down.stdout
        assert not state_path.exists()
        for _ in range(40):
            if not diagnostics.is_pid_alive(started_pid):
                break
            time.sleep(0.05)
        assert not diagnostics.is_pid_alive(started_pid)
        started_pid = None
    finally:
        if started_pid and diagnostics.is_pid_alive(started_pid):
            with contextlib.suppress(Exception):
                os.kill(started_pid, 15)
        fake.close()


def test_default_http_port_occupied_by_orphan_auto_falls_back(tmp_path):
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        blocker.bind(("127.0.0.1", 18976))
        blocker.listen(1)
    except OSError:
        blocker.close()
        pytest.skip("port 18976 already in use on host; skipping collision simulation")

    fake = FakeAddon()
    proj = tmp_path / "proj"
    proj.mkdir()
    env = dict(os.environ)
    env.pop("BLENDER_CLI_STATE_DIR", None)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    env["XDG_RUNTIME_DIR"] = "/nonexistent/run-user"

    started_pid = None
    try:
        up = _run_cli_in_env(["up", "--blender-port", str(fake.port)], proj, env)
        assert up.returncode == 0, f"{up.stdout}\n{up.stderr}"
        assert "自动改用系统分配的空闲端口" in up.stderr
        state = json.loads((proj / ".blender_cli" / "default.json").read_text(encoding="utf-8"))
        assert state["port"] != 18976
        started_pid = state["pid"]

        st = _run_cli_in_env(["status"], proj, env)
        assert st.returncode == 0, st.stderr
        down = _run_cli_in_env(["down"], proj, env)
        assert down.returncode == 0 and "bridge stopped" in down.stdout
        started_pid = None
    finally:
        blocker.close()
        fake.close()


def test_main_catches_oserror_without_traceback_and_supports_json(monkeypatch, capsys):
    def broken(*_args, **_kwargs):
        raise OSError(30, "Read-only file system", "/run/user/1000/blender-cli")

    monkeypatch.setattr(cli, "_cmd_status", broken)
    assert cli.main(["status", "--json"]) == 5
    captured = capsys.readouterr()
    body = json.loads(captured.out)
    assert body["ok"] is False and body["error"]["code"] == "LOCAL_FS_ERROR"
    assert "Traceback" not in captured.out and "Traceback" not in captured.err

    monkeypatch.setattr(cli, "_cmd_status", broken)
    assert cli.main(["status"]) == 5
    captured = capsys.readouterr()
    assert "LOCAL_FS_ERROR" in captured.err and "Traceback" not in captured.err
