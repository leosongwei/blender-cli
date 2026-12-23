# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import io
import json
import shlex
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from blender_cli import cli
from blender_cli.server import write_state_file


@pytest.fixture
def mock_bridge(monkeypatch):
    transport_holder = {"transport": None}
    calls = []
    trust_flags = []
    original_client = httpx.Client

    def client_factory(*args, **kwargs):
        trust_flags.append(kwargs.get("trust_env"))
        kwargs["trust_env"] = False
        if transport_holder["transport"] is not None and "transport" not in kwargs:
            kwargs["transport"] = transport_holder["transport"]
        return original_client(*args, **kwargs)

    monkeypatch.setattr(cli.httpx, "Client", client_factory)
    monkeypatch.setattr(cli, "_http_transport", None)

    class Helper:
        pass

    helper = Helper()
    helper.calls = calls
    helper.trust_flags = trust_flags

    def set_handler(responder):
        def transport_handler(request: httpx.Request) -> httpx.Response:
            body = None
            if request.content:
                body = json.loads(request.content.decode("utf-8"))
            calls.append(
                {
                    "method": request.method,
                    "path": request.url.path,
                    "query": dict(request.url.params),
                    "url": str(request.url),
                    "headers": dict(request.headers),
                    "json": body,
                }
            )
            return responder(request, body)

        transport_holder["transport"] = httpx.MockTransport(transport_handler)

    def set_state(url="http://bridge.test", token="tok", name="default", extra=None):
        state = {
            "name": name,
            "url": url,
            "host": "127.0.0.1",
            "port": 18976,
            "pid": 12345,
            "token": token,
            "blender_host": "127.0.0.1",
            "blender_port": 19876,
            "started_at": 1.0,
        }
        if extra:
            state.update(extra)
        write_state_file(name, state)
        return state

    helper.set_handler = set_handler
    helper.set_state = set_state
    return helper


def test_exec_sources_and_priority(mock_bridge, tmp_path, monkeypatch, capsys):
    seen = []
    mock_bridge.set_state()

    def responder(request, body):
        seen.append(body)
        return httpx.Response(
            200,
            json={
                "ok": True,
                "elapsed_ms": 3,
                "result": {
                    "success": True,
                    "stdout": f"OUT:{body['code'].strip()}\n",
                    "stderr": "",
                    "exception": None,
                },
            },
        )

    mock_bridge.set_handler(responder)

    monkeypatch.setattr(sys, "stdin", io.StringIO("print('stdin code')\n"))
    assert cli.main(["exec"]) == 0
    assert capsys.readouterr().out == "OUT:print('stdin code')\n"
    assert seen[-1]["code"] == "print('stdin code')\n"

    code_file = tmp_path / "script.py"
    code_file.write_text("print('from file')", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO("SHOULD NOT USE"))
    assert cli.main(["exec", "print('positional')", "-f", str(code_file)]) == 0
    capsys.readouterr()
    assert seen[-1]["code"] == "print('from file')"

    assert cli.main(["exec", "print('arg code')"]) == 0
    capsys.readouterr()
    assert seen[-1]["code"] == "print('arg code')"

    monkeypatch.setattr(sys, "stdin", io.StringIO("dash stdin"))
    assert cli.main(["exec", "-"]) == 0
    capsys.readouterr()
    assert seen[-1]["code"] == "dash stdin"

    assert mock_bridge.trust_flags
    assert all(flag is False for flag in mock_bridge.trust_flags)
    assert mock_bridge.calls[0]["headers"]["authorization"] == "Bearer tok"


def test_exec_stdout_stderr_discipline_and_json_mode(mock_bridge, capsys):
    mock_bridge.set_state()

    def responder(request, body):
        if body["code"] == "fail":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "result": {
                        "success": False,
                        "stdout": "partial before crash\n",
                        "stderr": "script stderr\n",
                        "exception": {
                            "type": "KeyError",
                            "message": "'foo'",
                            "traceback": 'Traceback (most recent call last):\n  File "<blender-cli>", line 3\nKeyError: \'foo\'\n',
                        },
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "success": True,
                    "stdout": "only script stdout\n",
                    "stderr": "note-err\n",
                    "exception": None,
                },
            },
        )

    mock_bridge.set_handler(responder)
    assert cli.main(["exec", "print('ok')"]) == 0
    captured = capsys.readouterr()
    assert captured.out == "only script stdout\n"
    assert "note-err" in captured.err

    assert cli.main(["exec", "fail"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "partial before crash\n"
    assert "script stderr" in captured.err
    assert "PythonError (KeyError): 'foo'" in captured.err
    assert '<blender-cli>", line 3' in captured.err

    assert cli.main(["exec", "fail", "--json"]) == 1
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["result"]["success"] is False
    assert parsed["result"]["stdout"] == "partial before crash\n"

    # Successful script with no stdout prints a stderr note but leaves stdout empty.
    mock_bridge.set_handler(
        lambda r, b: httpx.Response(
            200,
            json={
                "ok": True,
                "result": {"success": True, "stdout": "", "stderr": "", "exception": None},
            },
        )
    )
    assert cli.main(["exec", "x = 1"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ok (no stdout output)" in captured.err


def test_exec_empty_or_tty_stdin_and_missing_bridge_exit_codes(mock_bridge, monkeypatch, capsys):
    class TtyStdin(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", TtyStdin(""))
    assert cli.main(["exec"]) == 2
    assert "blender-cli exec" in capsys.readouterr().err

    monkeypatch.setattr(sys, "stdin", io.StringIO("   \n"))
    assert cli.main(["exec"]) == 2
    assert "code must not be empty" in capsys.readouterr().err

    rc = cli.main(["exec", "print(1)"])
    captured = capsys.readouterr()
    assert rc == 5
    assert "blender-cli up" in captured.err
    assert "Bridge 未运行" in captured.err

    rc = cli.main(["exec", "print(1)", "--name", "projA"])
    captured = capsys.readouterr()
    assert rc == 5
    assert "--name projA" in captured.err


@pytest.mark.parametrize(
    "http_status,error_code,expected_exit",
    [
        (400, "BAD_REQUEST", 2),
        (401, "UNAUTHORIZED", 6),
        (403, "FORBIDDEN", 6),
        (502, "BLENDER_UNREACHABLE", 3),
        (502, "UPSTREAM_BROKEN", 3),
        (502, "ADDON_ERROR", 3),
        (504, "UPSTREAM_TIMEOUT", 4),
        (409, "UPSTREAM_BUSY", 7),
        (500, "BRIDGE_INTERNAL_ERROR", 9),
    ],
)
def test_bridge_error_exit_code_mapping(mock_bridge, capsys, http_status, error_code, expected_exit):
    mock_bridge.set_state()

    def responder(request, body):
        return httpx.Response(
            http_status,
            json={
                "ok": False,
                "error": {"code": error_code, "message": "bad thing", "hint": "do next"},
                "in_flight": (
                    {"type": "execute", "elapsed_sec": 2.5, "started_at": 1.0}
                    if http_status == 409
                    else None
                ),
            },
        )

    mock_bridge.set_handler(responder)
    rc = cli.main(["exec", "print(1)"])
    captured = capsys.readouterr()
    assert rc == expected_exit
    assert f"[{error_code}]" in captured.err
    assert "Hint:" in captured.err
    assert captured.out == ""


def test_transport_errors_connect_and_timeout(mock_bridge, capsys):
    mock_bridge.set_state()

    def connect_fail(request, body):
        raise httpx.ConnectError("connection refused", request=request)

    mock_bridge.set_handler(connect_fail)
    assert cli.main(["exec", "print(1)"]) == 5
    assert "blender-cli up" in capsys.readouterr().err

    def timeout_fail(request, body):
        raise httpx.ReadTimeout("read timed out", request=request)

    mock_bridge.set_handler(timeout_fail)
    assert cli.main(["exec", "print(1)"]) == 4
    assert capsys.readouterr().err


def test_shot_stdout_single_absolute_path_and_scene_call(mock_bridge, tmp_path, monkeypatch, capsys):
    mock_bridge.set_state()
    monkeypatch.chdir(tmp_path)
    seen = []

    def responder(request, body):
        seen.append((request.url.path, body))
        if request.url.path == "/v1/screenshot":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "elapsed_ms": 12,
                    "result": {
                        "filepath": body["filepath"],
                        "width": 800,
                        "height": 600,
                        "method": "offscreen",
                    },
                },
            )
        return httpx.Response(
            200,
            json={"ok": True, "result": {"name": "Scene", "objects": [], "echo": body}},
        )

    mock_bridge.set_handler(responder)
    assert cli.main(["shot", "--max-size", "800"]) == 0
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    assert len(lines) == 1
    path = Path(lines[0])
    assert path.is_absolute()
    assert path.parent == tmp_path / ".blender_shots"
    assert path.suffix == ".png"
    assert path.parent.is_dir()
    assert seen[-1][1]["filepath"] == str(path)
    assert "[shot] 800x600 (offscreen," in captured.err

    assert cli.main(["scene", "--limit", "5", "--filter", "Cube"]) == 0
    captured = capsys.readouterr()
    parsed = json.loads(captured.out)
    assert parsed["name"] == "Scene" and "ok" not in parsed

    assert cli.main(["scene", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True

    assert cli.main(["call", "ping", "--params", '{"x": 1}']) == 0
    assert json.loads(capsys.readouterr().out)["echo"]["params"] == {"x": 1}
    assert seen[-1] == ("/v1/command", {"type": "ping", "params": {"x": 1}, "timeout": 30.0})

    assert cli.main(["call", "ping", "--params", "{bad"]) == 2
    capsys.readouterr()


def test_status_ready_busy_unreachable_text_and_json(mock_bridge, capsys):
    mock_bridge.set_state()
    state_holder = {"state": "ready"}

    def responder(request, body):
        st = state_holder["state"]
        up = {
            "host": "127.0.0.1",
            "port": 19876,
            "state": st,
            "connected": st != "unreachable",
            "busy": st == "busy",
            "in_flight": (
                {"type": "execute", "elapsed_sec": 34.2, "started_at": 10.0} if st == "busy" else None
            ),
            "command_count": 12,
            "blender_version": "4.5.0",
            "scene_name": "Scene",
        }
        return httpx.Response(
            200,
            json={
                "ok": True,
                "bridge": {
                    "name": "default",
                    "pid": 1,
                    "started_at": 1,
                    "blender_host": "127.0.0.1",
                    "blender_port": 19876,
                },
                "upstreams": [up],
            },
        )

    mock_bridge.set_handler(responder)
    assert cli.main(["status"]) == 0
    assert "blender: ready (version=4.5.0, scene=Scene)" in capsys.readouterr().out

    state_holder["state"] = "busy"
    assert cli.main(["status"]) == 0
    text = capsys.readouterr().out
    assert "blender: busy" in text and "running_for=34.2s" in text

    state_holder["state"] = "unreachable"
    assert cli.main(["status"]) == 3
    assert "blender: unreachable" in capsys.readouterr().out

    assert cli.main(["status", "--json", "--no-probe"]) == 3
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_logs_tail_and_missing(mock_bridge, capsys):
    log_path = cli.runtime_dir() / "default.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("".join(f"line-{i}\n" for i in range(150)), encoding="utf-8")
    assert cli.main(["logs", "-n", "5"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [f"line-{i}" for i in range(145, 150)]

    log_path.unlink()
    assert cli.main(["logs"]) == 0
    capsys.readouterr()


class FakeTmux:
    def __init__(self):
        self.sessions = set()
        self.calls = []
        self.on_new = None
        self.new_session_error = None
        self.duplicate_on_create = False

    def __call__(self, cmd, *args, **kwargs):
        self.calls.append(list(cmd))
        assert cmd[0] == "/usr/bin/tmux" or cmd[0].endswith("tmux")
        sub = cmd[1]
        if sub == "has-session":
            target = cmd[cmd.index("-t") + 1]
            return subprocess.CompletedProcess(cmd, 0 if target in self.sessions else 1, "", "")
        if sub == "kill-session":
            target = cmd[cmd.index("-t") + 1]
            self.sessions.discard(target)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if sub == "new-session":
            if self.new_session_error:
                return subprocess.CompletedProcess(cmd, 1, "", self.new_session_error)
            if self.duplicate_on_create:
                self.sessions.add(cmd[cmd.index("-s") + 1])
                if self.on_new:
                    self.on_new(cmd)
                return subprocess.CompletedProcess(cmd, 1, "", "duplicate session: blender-bridge")
            target = cmd[cmd.index("-s") + 1]
            self.sessions.add(target)
            if self.on_new:
                self.on_new(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 1, "", "unexpected")


def test_up_already_running_skips_new_session(mock_bridge, monkeypatch, capsys):
    mock_bridge.set_state()
    fake_tmux = FakeTmux()
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/tmux")
    monkeypatch.setattr(cli.subprocess, "run", fake_tmux)
    mock_bridge.set_handler(
        lambda r, b: httpx.Response(200, json={"ok": True, "service": "blender-cli-server", "name": "default"})
    )

    rc = cli.main(["up"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "bridge already running: http://bridge.test" in out
    assert not any(c[1] == "new-session" for c in fake_tmux.calls)


def test_up_tmux_command_escaping_no_token_and_non_default_port_zero(mock_bridge, monkeypatch, capsys):
    fake_tmux = FakeTmux()
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/tmux")
    monkeypatch.setattr(cli.subprocess, "run", fake_tmux)
    spaced_python = "/opt/my python/bin/python3"
    monkeypatch.setattr(sys, "executable", spaced_python)

    def on_new(cmd):
        shell_cmd = cmd[-1]
        assert shell_cmd.startswith("exec ")
        assert "--token" not in shell_cmd
        write_state_file(
            "projA",
            {
                "name": "projA",
                "url": "http://127.0.0.1:23456",
                "host": "127.0.0.1",
                "port": 23456,
                "pid": 99999,
                "token": "secret-token-never-in-argv",
                "blender_host": "127.0.0.1",
                "blender_port": 19877,
                "started_at": 1.0,
            },
        )

    fake_tmux.on_new = on_new
    mock_bridge.set_handler(lambda r, b: httpx.Response(200, json={"ok": True, "upstreams": []}))

    rc = cli.main(["up", "--tmux", "--name", "projA", "--blender-port", "19877"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "bridge started: http://127.0.0.1:23456" in captured.out

    new_calls = [c for c in fake_tmux.calls if c[1] == "new-session"]
    assert len(new_calls) == 1
    shell_cmd = new_calls[0][-1]
    tokens = shlex.split(shell_cmd)
    assert tokens[0] == "exec"
    assert tokens[1] == spaced_python
    assert tokens[2:4] == ["-m", "blender_cli.server"]
    assert "--token" not in tokens
    port_idx = tokens.index("--port")
    assert tokens[port_idx + 1] == "0"
    assert "--blender-port" in tokens
    assert tokens[tokens.index("--blender-port") + 1] == "19877"
    assert "secret-token-never-in-argv" not in shell_cmd
    assert new_calls[0][new_calls[0].index("-s") + 1] == "blender-bridge-projA"


def test_up_tolerates_duplicate_session_and_missing_tmux(mock_bridge, monkeypatch, capsys):
    fake_tmux = FakeTmux()
    fake_tmux.duplicate_on_create = True
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/tmux")
    monkeypatch.setattr(cli.subprocess, "run", fake_tmux)

    def on_new(cmd):
        write_state_file(
            "default",
            {
                "name": "default",
                "url": "http://127.0.0.1:18976",
                "host": "127.0.0.1",
                "port": 18976,
                "pid": 88888,
                "token": "tok2",
                "blender_host": "127.0.0.1",
                "blender_port": 19876,
                "started_at": 1.0,
            },
        )

    fake_tmux.on_new = on_new
    mock_bridge.set_handler(
        lambda r, b: httpx.Response(200, json={"ok": True, "name": "default", "upstreams": []})
    )
    assert cli.main(["up", "--tmux"]) == 0
    assert "bridge started:" in capsys.readouterr().out

    monkeypatch.setattr(cli.shutil, "which", lambda name: None)
    assert cli.main(["up", "--tmux"]) == 8
    assert "tmux" in capsys.readouterr().err


def test_up_immediate_session_death_reports_logs(mock_bridge, monkeypatch, capsys):
    def crash_run(cmd, **kwargs):
        if cmd[1] == "new-session":
            (cli.runtime_dir() / "default.log").write_text("Traceback: boom line\n", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return subprocess.CompletedProcess(cmd, 1, "", "no session")

    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/tmux")
    monkeypatch.setattr(cli.subprocess, "run", crash_run)
    mock_bridge.set_handler(lambda r, b: httpx.Response(503, json={"ok": False}))

    start = time.monotonic()
    rc = cli.main(["up", "--tmux"])
    elapsed = time.monotonic() - start
    assert rc == 8
    assert elapsed < 2.0
    err = capsys.readouterr().err
    assert "Traceback: boom line" in err
    assert "Hint:" in err


def test_down_kills_stuck_tmux_even_if_shutdown_unreachable(mock_bridge, monkeypatch, capsys):
    mock_bridge.set_state()
    fake_tmux = FakeTmux()
    fake_tmux.sessions.add("blender-bridge")
    monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/tmux")
    monkeypatch.setattr(cli.subprocess, "run", fake_tmux)

    def raise_connect(request, body):
        raise httpx.ConnectError("refused", request=request)

    mock_bridge.set_handler(raise_connect)
    fake_now = {"t": 0.0}
    monkeypatch.setattr(cli.time, "monotonic", lambda: fake_now["t"])
    monkeypatch.setattr(cli.time, "sleep", lambda dt: fake_now.__setitem__("t", fake_now["t"] + max(dt, 0.5)))

    assert cli.main(["down"]) == 0
    assert "bridge stopped" in capsys.readouterr().out
    assert any(c[1] == "kill-session" for c in fake_tmux.calls)
    assert "blender-bridge" not in fake_tmux.sessions
    assert not (cli.runtime_dir() / "default.json").exists()

    assert cli.main(["down"]) == 0
    capsys.readouterr()


def test_install_addon_paths_no_overwrite_and_manual_fallback(tmp_path, monkeypatch, capsys):
    addons = tmp_path / "addons"
    addons.mkdir()
    assert cli.main(["install-addon", "--addons-dir", str(addons)]) == 0
    installed = addons / "blender_cli_addon.py"
    assert installed.is_file()
    content = installed.read_text(encoding="utf-8")
    assert "Blender CLI Bridge" in content
    out = capsys.readouterr().out
    assert str(installed) in out and "Save Preferences" in out

    installed.write_text("CUSTOMIZED", encoding="utf-8")
    assert cli.main(["install-addon", "--addons-dir", str(addons), "--no-overwrite"]) == 0
    assert installed.read_text(encoding="utf-8") == "CUSTOMIZED"
    capsys.readouterr()

    assert cli.main(["install-addon", "--addons-dir", str(addons)]) == 0
    assert installed.read_text(encoding="utf-8") == content
    capsys.readouterr()

    missing = tmp_path / "does-not-exist"
    assert cli.main(["install-addon", "--addons-dir", str(missing)]) == 2
    err = capsys.readouterr().err
    assert "Install" in err and "blender_cli_addon.py" in err

    monkeypatch.setenv("BLENDER_ADDONS_DIR", str(addons))
    assert cli.main(["install-addon"]) == 0
    capsys.readouterr()
    monkeypatch.delenv("BLENDER_ADDONS_DIR")

    assert cli.main(["install-addon", "--print-path"]) == 0
    printed = Path(capsys.readouterr().out.strip())
    assert printed.name == "blender_cli_addon.py" and printed.is_file()

    fake_home = tmp_path / "home"
    (fake_home / ".config" / "blender" / "3.6").mkdir(parents=True)
    (fake_home / ".config" / "blender" / "4.5").mkdir(parents=True)
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr(sys, "platform", "linux")
    assert cli.main(["install-addon"]) == 0
    capsys.readouterr()
    assert (
        fake_home / ".config" / "blender" / "4.5" / "scripts" / "addons" / "blender_cli_addon.py"
    ).is_file()

    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: empty_home))
    assert cli.main(["install-addon"]) == 2
    assert "Install" in capsys.readouterr().err


def test_stale_tmux_env_cleanup(monkeypatch, tmp_path):
    monkeypatch.setenv("TMUX", "/definitely/missing/socket,123,0")
    monkeypatch.setenv("TMUX_PANE", "%1")
    cli._clean_stale_tmux_env()
    import os

    assert "TMUX" not in os.environ and "TMUX_PANE" not in os.environ

    real_socket = tmp_path / "tmux.sock"
    real_socket.touch()
    monkeypatch.setenv("TMUX", f"{real_socket},123,0")
    monkeypatch.setenv("TMUX_PANE", "%1")
    cli._clean_stale_tmux_env()
    assert os.environ["TMUX"] == f"{real_socket},123,0"


def test_global_name_before_and_after_subcommand_and_tokenless_state(mock_bridge, capsys):
    mock_bridge.set_state(url="http://proja.test:19001", token="token-A", name="projA")

    def responder(request, body):
        assert request.headers.get("authorization") == "Bearer token-A"
        assert request.url.host == "proja.test"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "bridge": {"name": "projA", "blender_host": "127.0.0.1", "blender_port": 19876},
                "upstreams": [
                    {"host": "127.0.0.1", "port": 19876, "state": "ready", "connected": True, "busy": False, "in_flight": None, "command_count": 0}
                ],
            },
        )

    mock_bridge.set_handler(responder)
    assert cli.main(["--name", "projA", "status", "--no-probe"]) == 0
    capsys.readouterr()
    assert cli.main(["status", "--no-probe", "--name", "projA"]) == 0
    capsys.readouterr()

    # A state file with missing token is not treated as a healthy running bridge by `up`.
    write_state_file(
        "projA",
        {"name": "projA", "url": "http://proja.test:19001", "pid": 12345},
    )
    monkeypatch = pytest.MonkeyPatch()
    try:
        fake_tmux = FakeTmux()

        def on_new(cmd):
            mock_bridge.set_state(url="http://proja.test:19002", token="token-A2", name="projA")

        fake_tmux.on_new = on_new
        monkeypatch.setattr(cli.shutil, "which", lambda name: "/usr/bin/tmux")
        monkeypatch.setattr(cli.subprocess, "run", fake_tmux)
        mock_bridge.set_handler(lambda r, b: httpx.Response(200, json={"ok": True, "upstreams": []}))
        assert cli.main(["up", "--tmux", "--name", "projA"]) == 0
        capsys.readouterr()
        assert any(c[1] == "new-session" for c in fake_tmux.calls)
    finally:
        monkeypatch.undo()


def test_install_skills_default_cwd_project_dir_and_skills_dir(tmp_path, monkeypatch, capsys):
    from importlib import resources

    repo_skill = (
        Path(__file__).resolve().parent.parent / "skills" / "blender" / "SKILL.md"
    ).read_text(encoding="utf-8")
    packaged = resources.files("blender_cli").joinpath("resources/skills/blender/SKILL.md")
    assert packaged.read_text(encoding="utf-8") == repo_skill, (
        "skills/blender/SKILL.md and packaged resource must stay in sync"
    )

    proj = tmp_path / "myproj"
    proj.mkdir()
    monkeypatch.chdir(proj)
    assert cli.main(["install-skills"]) == 0
    dest = proj / ".agents" / "skills" / "blender" / "SKILL.md"
    assert dest.is_file()
    assert dest.read_text(encoding="utf-8") == repo_skill
    assert dest.read_text(encoding="utf-8").startswith("---\nname: blender\n")
    assert str(dest) in capsys.readouterr().out

    # Default overwrites stale copies so skill updates land cleanly.
    dest.write_text("LOCAL OLD", encoding="utf-8")
    assert cli.main(["install-skills"]) == 0
    assert dest.read_text(encoding="utf-8") == repo_skill
    capsys.readouterr()

    # --no-overwrite preserves local edits.
    dest.write_text("LOCAL EDIT", encoding="utf-8")
    assert cli.main(["install-skills", "--no-overwrite"]) == 0
    assert dest.read_text(encoding="utf-8") == "LOCAL EDIT"
    assert "Skipped" in capsys.readouterr().out

    # Sibling skills in .agents/skills are untouched.
    sibling = proj / ".agents" / "skills" / "other-skill" / "SKILL.md"
    sibling.parent.mkdir(parents=True)
    sibling.write_text("KEEP ME", encoding="utf-8")

    # --project-dir targets another project's .agents/skills from anywhere.
    other_proj = tmp_path / "otherproj"
    other_proj.mkdir()
    assert cli.main(["install-skills", "--project-dir", str(other_proj)]) == 0
    assert (other_proj / ".agents" / "skills" / "blender" / "SKILL.md").read_text(encoding="utf-8") == repo_skill
    assert sibling.read_text(encoding="utf-8") == "KEEP ME"
    assert not (proj / "otherproj" / ".agents").exists()
    capsys.readouterr()

    # --skills-dir installs straight into a user-level skills root (no .agents created).
    user_skills = tmp_path / "user-skills-home"
    assert cli.main(["install-skills", "--skills-dir", str(user_skills)]) == 0
    assert (user_skills / "blender" / "SKILL.md").read_text(encoding="utf-8") == repo_skill
    assert not (proj / ".agents" / "blender").exists()
    capsys.readouterr()

    # --project-dir and --skills-dir are mutually exclusive (argparse exits 2).
    with pytest.raises(SystemExit) as exc_info:
        cli.main(["install-skills", "--project-dir", str(proj), "--skills-dir", str(user_skills)])
    assert exc_info.value.code == 2
