# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import argparse
import collections
import contextlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx

from . import __version__, diagnostics
from .server import NAME_RE, STATE_DIR_ENV, runtime_dir as _server_runtime_dir

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]

HTTP_TIMEOUT_MARGIN_SEC = 15.0
DEFAULT_BRIDGE_TIMEOUT_SEC = 120.0
COMMAND_TYPE_RE = re.compile(r"^[a-z_]{1,40}$")
_http_transport: httpx.BaseTransport | None = None


class _ClientTransportError(Exception):
    def __init__(self, exit_code: int, message: str, hint: str) -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.message = message
        self.hint = hint


def runtime_dir(create: bool = False) -> Path:
    return _server_runtime_dir(create=create)


def _state_path(name: str) -> Path:
    return runtime_dir(create=False) / f"{name}.json"


def _log_path(name: str) -> Path:
    return runtime_dir(create=False) / f"{name}.log"


def _tmux_session_name(name: str) -> str:
    return "blender-bridge" if name == "default" else f"blender-bridge-{name}"


def _bridge_name(args: argparse.Namespace) -> str:
    explicit = getattr(args, "name", None)
    name = explicit or os.environ.get("BLENDER_BRIDGE_NAME") or "default"
    return name


def _explicit_name_given(args: argparse.Namespace) -> bool:
    return bool(getattr(args, "name", None))


def _new_client(timeout: httpx.Timeout | float, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    kwargs: dict[str, Any] = {"timeout": timeout, "trust_env": False}
    chosen_transport = transport if transport is not None else _http_transport
    if chosen_transport is not None:
        kwargs["transport"] = chosen_transport
    return httpx.Client(**kwargs)


def _business_httpx_timeout(business_timeout: float | None) -> httpx.Timeout:
    effective = DEFAULT_BRIDGE_TIMEOUT_SEC if business_timeout is None else float(business_timeout)
    return httpx.Timeout(effective + HTTP_TIMEOUT_MARGIN_SEC, connect=3.0, write=15.0, pool=10.0)


def _resolve_bridge_connection(args: argparse.Namespace) -> tuple[str, str, str | None]:
    url_arg = getattr(args, "url", None)
    if url_arg:
        token = getattr(args, "token", None) or os.environ.get("BLENDER_BRIDGE_TOKEN") or ""
        return url_arg.rstrip("/"), token, None

    name = _bridge_name(args)
    path = _state_path(name)
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError, json.JSONDecodeError):
        data = None
    if not isinstance(data, dict):
        hint = f"Bridge 未运行或状态文件缺失 ({path})。请先执行: blender-cli up"
        if _explicit_name_given(args) or os.environ.get("BLENDER_BRIDGE_NAME"):
            hint += f" --name {name}"
        raise _ClientTransportError(5, hint, hint)

    url = data.get("url")
    token = data.get("token")
    if not isinstance(url, str) or not url or not isinstance(token, str) or not token:
        hint = f"Bridge 未运行或状态文件缺失 ({path})。请先执行: blender-cli up"
        if name != "default":
            hint += f" --name {name}"
        raise _ClientTransportError(5, hint, hint)
    return url.rstrip("/"), token, name


def _http_json(
    args: argparse.Namespace,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    httpx_timeout: httpx.Timeout,
    base_url: str | None = None,
    token: str | None = None,
) -> tuple[int, dict[str, Any]]:
    try:
        resolved_url, resolved_token, _ = (
            (base_url, token, None)
            if base_url is not None and token is not None
            else _resolve_bridge_connection(args)
        )
    except _ClientTransportError:
        raise

    headers = {"Authorization": f"Bearer {resolved_token}"} if resolved_token else {}
    url = f"{resolved_url}{path}"
    try:
        with _new_client(httpx_timeout) as client:
            response = client.request(method, url, json=json_body, headers=headers)
    except httpx.TimeoutException as exc:
        raise _ClientTransportError(
            4,
            f"HTTP request to bridge timed out: {exc}",
            "若是建模/执行命令超时，请先运行 blender-cli status 查看是否 busy，切勿盲目重发。",
        ) from exc
    except httpx.ConnectError as exc:
        raise _ClientTransportError(
            5,
            f"Cannot connect to bridge at {resolved_url}: {exc}",
            "请先执行 blender-cli up（可用 blender-cli logs -n 50 查看启动日志）。",
        ) from exc
    except httpx.TransportError as exc:
        raise _ClientTransportError(
            5,
            f"HTTP transport error talking to bridge: {exc}",
            "请运行 blender-cli status 或 blender-cli up 检查 bridge。",
        ) from exc

    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        payload = {
            "ok": False,
            "error": {
                "code": "INVALID_BRIDGE_RESPONSE",
                "message": f"Bridge returned HTTP {response.status_code} with non-JSON body.",
            },
        }
    return response.status_code, payload


def _exit_code_for_bridge_error(status_code: int, payload: dict[str, Any]) -> int:
    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    code = str(error.get("code") or "")
    by_code = {
        "BAD_REQUEST": 2,
        "INVALID_PARAMS": 2,
        "UNAUTHORIZED": 6,
        "FORBIDDEN": 6,
        "BLENDER_UNREACHABLE": 3,
        "UPSTREAM_BROKEN": 3,
        "UPSTREAM_PROTOCOL_ERROR": 3,
        "ADDON_ERROR": 3,
        "UPSTREAM_TIMEOUT": 4,
        "UPSTREAM_BUSY": 7,
        "BRIDGE_INTERNAL_ERROR": 9,
    }
    if code in by_code:
        return by_code[code]
    by_status = {400: 2, 401: 6, 403: 6, 409: 7, 502: 3, 504: 4, 500: 9}
    return by_status.get(status_code, 9 if status_code >= 500 else 2)


def _format_in_flight(in_flight: Any) -> str | None:
    if not isinstance(in_flight, dict) or not in_flight:
        return None
    cmd_type = in_flight.get("type", "?")
    elapsed = in_flight.get("elapsed_sec")
    if elapsed is not None:
        return f"type={cmd_type}, running_for={elapsed}s, started_at={in_flight.get('started_at')}"
    return f"type={cmd_type}, started_at={in_flight.get('started_at')}"


def _report_error(
    args: argparse.Namespace,
    payload: dict[str, Any],
    exit_code: int,
    *,
    status_code: int | None = None,
) -> int:
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return exit_code

    error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
    code = error.get("code") or (f"HTTP_{status_code}" if status_code else "ERROR")
    message = error.get("message") or str(payload)
    print(f"Error [{code}]: {message}", file=sys.stderr)
    hint = error.get("hint")
    if hint:
        print(f"Hint: {hint}", file=sys.stderr)
    in_flight = payload.get("in_flight") or error.get("in_flight")
    formatted = _format_in_flight(in_flight)
    if formatted:
        print(f"in_flight: {formatted}", file=sys.stderr)
    diag = payload.get("diagnostics") if isinstance(payload.get("diagnostics"), dict) else None
    if diag:
        m_status = diag.get("matching_status") if isinstance(diag.get("matching_status"), dict) else {}
        if m_status.get("last_error"):
            print(f"addon last_error: {m_status['last_error']}", file=sys.stderr)
        action = diag.get("next_command") or diag.get("console_code")
        if action:
            print(f"Try: {action}", file=sys.stderr)
    return exit_code


def _handle_transport_error(args: argparse.Namespace, exc: _ClientTransportError) -> int:
    hint = exc.hint
    if exc.exit_code == 5 and "doctor" not in hint:
        name_part = f" --name {_bridge_name(args)}" if _bridge_name(args) != "default" else ""
        hint = f"{hint}；若 bridge 已在运行请执行: blender-cli doctor{name_part}"
    payload = {"ok": False, "error": {"code": "BRIDGE_UNREACHABLE", "message": exc.message, "hint": hint}}
    if exc.exit_code == 4:
        payload["error"]["code"] = "UPSTREAM_TIMEOUT"
        return _report_error(args, payload, 4)
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(exc.message if exc.message == exc.hint else f"Error: {exc.message}", file=sys.stderr)
        if hint != exc.message:
            print(f"Hint: {hint}", file=sys.stderr)
    return exc.exit_code


def _http_call(
    args: argparse.Namespace,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    business_timeout: float | None = 120.0,
) -> tuple[dict[str, Any] | None, int]:
    timeout_cfg = _business_httpx_timeout(business_timeout)
    try:
        status_code, payload = _http_json(
            args, method, path, json_body=json_body, httpx_timeout=timeout_cfg
        )
    except _ClientTransportError as exc:
        return None, _handle_transport_error(args, exc)

    if status_code >= 300 or payload.get("ok") is False:
        exit_code = _exit_code_for_bridge_error(status_code, payload)
        return None, _report_error(args, payload, exit_code, status_code=status_code)
    return payload, 0


def _read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def _remove_state_if_unchanged(name: str, previous_pid: Any = ...) -> None:
    path = _state_path(name)
    current = _read_json_file(path)
    if current is None:
        return
    if previous_pid is ... or current.get("pid") == previous_pid:
        with contextlib.suppress(OSError):
            path.unlink()


def _tail_file(path: Path, count: int) -> list[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return list(collections.deque(handle, maxlen=max(0, count)))
    except OSError:
        return []


@contextlib.contextmanager
def _up_lock(name: str, create_dir: bool = True):
    directory = runtime_dir(create=create_dir)
    if not create_dir and not directory.is_dir():
        yield
        return
    lock_path = directory / f"{name}.lock"
    flags = os.O_RDWR | (os.O_CREAT if create_dir else 0)
    try:
        fd = os.open(lock_path, flags, 0o600)
    except FileNotFoundError:
        yield
        return
    handle = os.fdopen(fd, "r+")
    try:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        if fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def _clean_stale_tmux_env() -> None:
    # When a sandbox/session inherited TMUX from a socket outside its mount namespace,
    # tmux fails to create/connect sockets. Clean only when the socket file is absent.
    tmux_value = os.environ.get("TMUX", "")
    if tmux_value:
        socket_path = tmux_value.split(",", 1)[0]
        if socket_path and not os.path.exists(socket_path):
            os.environ.pop("TMUX", None)
            os.environ.pop("TMUX_PANE", None)
    elif os.environ.get("TMUX_PANE") and not os.environ.get("TMUX"):
        os.environ.pop("TMUX_PANE", None)


def _tmux_run(tmux_bin: str, args_list: list[str]) -> subprocess.CompletedProcess[str]:
    _clean_stale_tmux_env()
    return subprocess.run([tmux_bin, *args_list], capture_output=True, text=True)


def _probe_healthz(url: str, expected_name: str | None = None) -> bool:
    try:
        with _new_client(httpx.Timeout(1.5, connect=1.0)) as client:
            resp = client.get(f"{url.rstrip('/')}/healthz")
        if resp.status_code != 200:
            return False
        body = resp.json()
        if not isinstance(body, dict) or body.get("ok") is not True:
            return False
        return expected_name is None or body.get("name") == expected_name
    except (httpx.HTTPError, ValueError):
        return False


def _report_up_readiness(url: str, token: str, blender_host: str, blender_port: int) -> None:
    try:
        with _new_client(httpx.Timeout(4.0, connect=1.0)) as client:
            resp = client.get(
                f"{url.rstrip('/')}/v1/status?probe=1",
                headers={"Authorization": f"Bearer {token}"},
            )
        body = resp.json() if resp.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        print("note: bridge is running; check Blender addon readiness with: blender-cli status", file=sys.stderr)
        return
    upstreams = body.get("upstreams") if isinstance(body, dict) else None
    if not isinstance(upstreams, list) or not upstreams:
        print("note: bridge is running; run blender-cli status to check the Blender addon.", file=sys.stderr)
        return
    selected = next(
        (
            u for u in upstreams
            if isinstance(u, dict) and u.get("host") == blender_host and u.get("port") == blender_port
        ),
        None,
    ) or next((u for u in upstreams if isinstance(u, dict)), None)
    if selected and selected.get("state") == "ready":
        version = selected.get("blender_version") or "?"
        print(f"blender addon: ready ({selected.get('host')}:{selected.get('port')}, version={version})")
        return
    state_label = selected.get("state") if selected else "unreachable"
    print(
        f"warning: bridge 已启动，但 Blender 插件尚未就绪（state={state_label}，目标 {blender_host}:{blender_port}）。",
        file=sys.stderr,
    )
    diag = selected.get("diagnostics") if isinstance(selected, dict) else None
    if isinstance(diag, dict):
        print(f"诊断 [{diag.get('code')}]: {diag.get('message')}", file=sys.stderr)
        print(f"建议: {diag.get('hint')}", file=sys.stderr)
        action = diag.get("next_command") or diag.get("console_code")
        if action:
            print(f"可直接执行: {action}", file=sys.stderr)
    else:
        print("可执行 blender-cli doctor 查看详细诊断。", file=sys.stderr)


def _refresh_addon_pointer_best_effort() -> None:
    try:
        state_dir = str(runtime_dir(create=True))
        for addon_path in diagnostics.installed_addon_files():
            try:
                pointer = addon_path.parent / diagnostics.STATE_POINTER_FILENAME
                tmp = pointer.with_name(f"{pointer.name}.{os.getpid()}.tmp")
                tmp.write_text(state_dir + "\n", encoding="utf-8")
                os.replace(tmp, pointer)
            except OSError:
                continue
    except OSError:
        pass


def _cmd_up(args: argparse.Namespace) -> int:
    name = _bridge_name(args)
    if not NAME_RE.fullmatch(name):
        print(f"Error: invalid --name {name!r}; must match ^[A-Za-z0-9_-]{{1,40}}$", file=sys.stderr)
        return 2
    if args.blender_port is not None and not (1 <= args.blender_port <= 65535):
        print("Error: --blender-port must be between 1 and 65535", file=sys.stderr)
        return 2
    if args.port is not None and not (0 <= args.port <= 65535):
        print("Error: --port must be between 0 and 65535", file=sys.stderr)
        return 2

    use_tmux = bool(getattr(args, "tmux", False))
    tmux_bin = shutil.which("tmux") if use_tmux else None
    if use_tmux and not tmux_bin:
        print(
            "Error: 未找到 tmux（仅 --tmux 模式需要 tmux），请安装 tmux 或去掉 --tmux 使用默认后台启动。",
            file=sys.stderr,
        )
        return 8

    blender_host = args.blender_host
    blender_port = args.blender_port if args.blender_port is not None else 19876
    tmux_name = _tmux_session_name(name)

    with _up_lock(name, create_dir=True):
        if getattr(args, "restart", False):
            _down_unlocked(name)
        state = _read_json_file(_state_path(name))
        if (
            state
            and isinstance(state.get("url"), str)
            and isinstance(state.get("token"), str)
            and state.get("token")
        ):
            url = state["url"].rstrip("/")
            if _probe_healthz(url, expected_name=name):
                existing_bp = state.get("blender_port")
                if args.blender_port is not None and existing_bp is not None and existing_bp != blender_port:
                    print(
                        f"note: existing bridge targets Blender port {existing_bp}, "
                        f"requested {blender_port}; not restarting a bridge in use "
                        f"(use --restart or a different --name).",
                        file=sys.stderr,
                    )
                print(f"bridge already running: {url}")
                token = str(state["token"])
                _report_up_readiness(url, token, str(state.get("blender_host", blender_host)), int(existing_bp or blender_port))
                _refresh_addon_pointer_best_effort()
                return 0

        if getattr(args, "ensure_addon", False):
            rc_install = _cmd_install_addon(
                argparse.Namespace(addons_dir=None, no_overwrite=False, print_path=False)
            )
            if rc_install != 0:
                print("warning: --ensure-addon 未能直接写入 Blender 插件目录，bridge 仍会继续启动。", file=sys.stderr)
        _refresh_addon_pointer_best_effort()

        if use_tmux:
            assert tmux_bin is not None
            tmux_state = _tmux_run(tmux_bin, ["has-session", "-t", tmux_name])
            if tmux_state.returncode == 0:
                _tmux_run(tmux_bin, ["kill-session", "-t", tmux_name])

        _remove_state_if_unchanged(name, state.get("pid") if state else ...)

        http_port = args.port if args.port is not None else (18976 if name == "default" else 0)
        if args.port is None and http_port != 0:
            port_open, _ = diagnostics.tcp_port_open("127.0.0.1", http_port, timeout=0.2)
            if port_open:
                print(
                    f"note: HTTP 端口 {http_port} 已被其他进程占用且不属于当前项目状态文件，自动改用系统分配的空闲端口。",
                    file=sys.stderr,
                )
                http_port = 0

        log_dir = runtime_dir(create=True)
        log_file = log_dir / f"{name}.log"
        server_argv = [
            sys.executable,
            "-m",
            "blender_cli.server",
            "--name",
            name,
            "--port",
            str(http_port),
            "--blender-host",
            blender_host,
            "--blender-port",
            str(blender_port),
            "--state-dir",
            str(log_dir),
        ]
        proc = None
        if use_tmux:
            assert tmux_bin is not None
            shell_cmd = f"exec {shlex.join(server_argv)} >> {shlex.quote(str(log_file))} 2>&1"
            _clean_stale_tmux_env()
            created = subprocess.run(
                [tmux_bin, "new-session", "-d", "-s", tmux_name, shell_cmd],
                capture_output=True,
                text=True,
            )
            if created.returncode != 0 and "duplicate session" not in (created.stderr or ""):
                print(
                    f"Error: tmux new-session failed: {(created.stderr or created.stdout or '').strip()}",
                    file=sys.stderr,
                )
                return 8
        else:
            log_handle = open(log_file, "ab")
            try:
                proc = subprocess.Popen(
                    server_argv,
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    close_fds=True,
                    cwd=str(log_dir.parent),
                )
            finally:
                log_handle.close()

        ready_url = None
        ready_token = None
        deadline = time.monotonic() + 10.0
        while True:
            current = _read_json_file(_state_path(name))
            if current and current.get("url") and current.get("token"):
                current_url = str(current["url"]).rstrip("/")
                try:
                    with _new_client(httpx.Timeout(1.5, connect=0.5)) as client:
                        resp = client.get(
                            f"{current_url}/v1/status?probe=0",
                            headers={"Authorization": f"Bearer {current['token']}"},
                        )
                    body = resp.json() if resp.status_code == 200 else None
                    if resp.status_code == 200 and isinstance(body, dict) and body.get("ok") is True:
                        ready_url, ready_token = current_url, str(current["token"])
                        break
                except (httpx.HTTPError, ValueError):
                    pass

            if proc is not None:
                if proc.poll() is not None:
                    break
            elif use_tmux:
                session_check = _tmux_run(tmux_bin, ["has-session", "-t", tmux_name])
                if session_check.returncode != 0:
                    break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.1, max(0.0, remaining)))

        if ready_url is not None and ready_token is not None:
            if use_tmux:
                print(
                    f"bridge started: {ready_url} (tmux session: {tmux_name}, "
                    f"blender target: {blender_host}:{blender_port})"
                )
            else:
                pid_label = proc.pid if proc is not None else "?"
                print(
                    f"bridge started: {ready_url} (pid={pid_label}, "
                    f"blender target: {blender_host}:{blender_port}, state_dir={log_dir})"
                )
            _report_up_readiness(ready_url, ready_token, blender_host, blender_port)
            return 0

        # Never leave a half-started child process behind on failed up.
        if proc is not None:
            with contextlib.suppress(Exception):
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()

        print(f"Error: bridge failed to become ready within 10s (state_dir={log_dir})", file=sys.stderr)
        for line in _tail_file(log_file, 40):
            sys.stderr.write(line if line.endswith("\n") else line + "\n")
        print(
            "Hint: 若提示端口被占用可换 --port 0 或 --name <其他名字>；日志在项目目录 .blender_cli/ 下",
            file=sys.stderr,
        )
        return 8


def _down_unlocked(name: str) -> None:
    _clean_stale_tmux_env()
    tmux_name = _tmux_session_name(name)
    tmux_bin = shutil.which("tmux")

    state = _read_json_file(_state_path(name))
    initial_pid = state.get("pid") if state else None
    url = state["url"].rstrip("/") if state and isinstance(state.get("url"), str) else None
    token = state["token"] if state and isinstance(state.get("token"), str) else None

    if url and token:
        try:
            with _new_client(httpx.Timeout(2.0, connect=0.8)) as client:
                client.post(
                    f"{url}/v1/shutdown",
                    json={},
                    headers={"Authorization": f"Bearer {token}"},
                )
        except Exception:
            pass

    # Bounded poll: server removes its own state file on clean exit.
    for _ in range(60):
        current = _read_json_file(_state_path(name))
        if current is None:
            break
        pid_now = current.get("pid")
        alive = diagnostics.is_pid_alive(pid_now) if isinstance(pid_now, int) else False
        if not alive:
            break
        time.sleep(0.05)

    current = _read_json_file(_state_path(name))
    pid_for_signal = current.get("pid") if current else None
    if diagnostics.is_bridge_server_pid(pid_for_signal):
        with contextlib.suppress(OSError):
            os.kill(pid_for_signal, signal.SIGTERM)
        for _ in range(30):
            if not diagnostics.is_pid_alive(pid_for_signal):
                break
            time.sleep(0.05)

    if tmux_bin:
        with contextlib.suppress(Exception):
            session_check = _tmux_run(tmux_bin, ["has-session", "-t", tmux_name])
            if session_check.returncode == 0:
                _tmux_run(tmux_bin, ["kill-session", "-t", tmux_name])

    current = _read_json_file(_state_path(name))
    if current is None or current.get("pid") == initial_pid:
        with contextlib.suppress(OSError):
            _state_path(name).unlink(missing_ok=True)


def _cmd_down(args: argparse.Namespace) -> int:
    name = _bridge_name(args)
    if not NAME_RE.fullmatch(name):
        print(f"Error: invalid --name {name!r}", file=sys.stderr)
        return 2
    with _up_lock(name, create_dir=False):
        _down_unlocked(name)
    print("bridge stopped")
    return 0


def _save_live_status_cache(diag: dict[str, Any]) -> None:
    if not diag.get("live_query") or not isinstance(diag.get("matching_status"), dict):
        return
    m_status = diag["matching_status"]
    pid = m_status.get("pid") or m_status.get("blender_pid")
    if not isinstance(pid, int) or pid <= 0:
        return
    directory = runtime_dir(create=False)
    tmp = directory / f".addon-cache-{pid}.{os.getpid()}.tmp"
    final = directory / f"addon-{pid}.json"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        snapshot = dict(m_status)
        snapshot["cached_from_tcp"] = True
        snapshot["cached_at"] = time.time()
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, final)
    except OSError:
        with contextlib.suppress(OSError):
            if tmp.exists():
                tmp.unlink()


def _cmd_doctor(args: argparse.Namespace) -> int:
    name = _bridge_name(args)
    if not NAME_RE.fullmatch(name):
        payload = {"ok": False, "error": {"code": "BAD_REQUEST", "message": f"invalid --name {name!r}"}}
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"Error [BAD_REQUEST]: invalid --name {name!r}", file=sys.stderr)
        return 2

    state_dir = runtime_dir(create=False)
    state_path = state_dir / f"{name}.json"
    state = _read_json_file(state_path)
    t_host = (
        getattr(args, "blender_host", None)
        or (state.get("blender_host") if state else None)
        or "127.0.0.1"
    )
    t_port = int(
        getattr(args, "blender_port", None)
        or (state.get("blender_port") if state else None)
        or 19876
    )

    url_arg = getattr(args, "url", None)
    url = (url_arg.rstrip("/") if url_arg else None) or (state.get("url") if state else None)
    token = (
        getattr(args, "token", None)
        or os.environ.get("BLENDER_BRIDGE_TOKEN")
        or (state.get("token") if state else None)
        or ""
    )

    bridge_running = False
    bridge_info: dict[str, Any] = {}
    bridge_error = None
    upstreams: list[dict[str, Any]] = []
    if isinstance(url, str) and url:
        base_url = url.rstrip("/")
        bridge_running = _probe_healthz(base_url)
        bridge_info = {"url": base_url, "healthz": bridge_running}
        if bridge_running and token:
            try:
                with _new_client(httpx.Timeout(5.0, connect=1.5)) as client:
                    resp = client.get(
                        f"{base_url}/v1/status?probe=1",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                body = resp.json() if resp.status_code == 200 else None
                if isinstance(body, dict) and body.get("ok") is True:
                    bridge_info["status_ok"] = True
                    bridge_info["pid"] = (body.get("bridge") or {}).get("pid")
                    if isinstance(body.get("upstreams"), list):
                        upstreams = body["upstreams"]
                else:
                    bridge_info["status_ok"] = False
                    bridge_error = f"HTTP {resp.status_code} from /v1/status (token mismatch or bad response)"
            except (httpx.HTTPError, ValueError) as exc:
                bridge_info["status_ok"] = False
                bridge_error = str(exc)
        elif bridge_running and not token:
            bridge_info["status_ok"] = False
            bridge_error = "bridge is running but no token found in project state file"
    else:
        bridge_info = {"url": None, "healthz": False}

    diag = diagnostics.summarize_target(
        str(t_host), t_port, state_dir=state_dir, probe_tcp=True
    )
    _save_live_status_cache(diag)
    addon_ok = diag["code"] in ("ADDON_HEALTHY", "ADDON_OLD_VERSION_NO_SERVER_STATUS")
    bridge_target_ready = False
    if bridge_running:
        matched_ups = [u for u in upstreams if u.get("port") == t_port]
        bridge_target_ready = bool(matched_ups) and matched_ups[0].get("state") == "ready"

    healthy = bool(bridge_running and bridge_target_ready and addon_ok)
    if healthy:
        exit_code = 0
    elif not bridge_running and addon_ok:
        exit_code = 5
    else:
        exit_code = 3

    result = {
        "ok": healthy,
        "bridge": bridge_info,
        "bridge_error": bridge_error,
        "state_file": str(state_path),
        "state_dir": str(state_dir),
        "addon_tcp_ok": addon_ok,
        "upstreams": upstreams,
        "diagnosis": diag,
    }

    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return exit_code

    url_label = bridge_info.get("url") or "(未找到 bridge 地址/状态文件)"
    print(
        f"bridge: {'running' if bridge_running else 'stopped or unreachable'} ({url_label})"
        + (f" [status: {bridge_error}]" if bridge_error else "")
    )
    print(f"state dir: {state_dir}")
    procs = diag.get("blender_processes") or []
    if procs:
        labels = [f"pid={p['pid']}{' (-b background)' if p.get('background') else ''}" for p in procs]
        print(f"blender process: {', '.join(labels)}")
    else:
        print("blender process: not detected in visible process list")
    addon_files = diag.get("installed_addon_paths") or []
    print(f"addon file: {addon_files[0] if addon_files else 'not installed'}")

    tcp_probe = diag.get("tcp_probe") or {}
    tcp_ok = diag["code"] in ("ADDON_HEALTHY", "ADDON_OLD_VERSION_NO_SERVER_STATUS")
    tcp_detail = (
        "responding to plugin ping"
        if tcp_ok
        else (tcp_probe.get("error") if isinstance(tcp_probe, dict) and tcp_probe.get("error") else "closed")
    )
    print(f"addon tcp {t_host}:{t_port}: {'ok' if tcp_ok else 'not ready'} ({tcp_detail})")
    print(f"diagnosis [{diag['code']}]: {diag['message']}")
    m_status = diag.get("matching_status") if isinstance(diag.get("matching_status"), dict) else {}
    if m_status.get("last_error"):
        print(f"addon last_error: {m_status['last_error']}")
    for other in diag.get("other_instances") or []:
        print(
            f"other addon instance: pid={other.get('pid')} port={other.get('port')} "
            f"listening={other.get('listening')}"
        )
    print(f"hint: {diag['hint']}")

    actions = []
    if not bridge_running:
        up_cmd = "blender-cli up" + (f" --name {name}" if name != "default" else "")
        actions.append(up_cmd)
    if diag.get("next_command"):
        actions.append(diag["next_command"])
    if diag.get("console_code"):
        actions.append(f"Blender Python Console 执行: {diag['console_code']}")
    if actions:
        print("next steps:")
        for idx, item in enumerate(dict.fromkeys(actions), 1):
            print(f"  {idx}. {item}")
    return exit_code


def _cmd_status(args: argparse.Namespace) -> int:
    probe_value = "1" if args.probe else "0"
    business_timeout = 15.0 if args.probe else 5.0
    payload, code = _http_call(args, "GET", f"/v1/status?probe={probe_value}", business_timeout=business_timeout)
    if payload is None:
        return code

    upstreams = payload.get("upstreams") if isinstance(payload.get("upstreams"), list) else []
    bridge_info = payload.get("bridge") if isinstance(payload.get("bridge"), dict) else {}
    target_host = bridge_info.get("blender_host", "")
    target_port = bridge_info.get("blender_port", "")

    selected = None
    for item in upstreams:
        if item.get("host") == target_host and item.get("port") == target_port:
            selected = item
            break
    if selected is None and upstreams:
        selected = upstreams[0]

    state = str(selected.get("state")) if selected else "unreachable"
    exit_code = 3 if state == "unreachable" else 0

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return exit_code

    resolved_url = getattr(args, "url", None)
    if not resolved_url:
        state_data = _read_json_file(_state_path(_bridge_name(args))) or {}
        resolved_url = state_data.get("url", "")
    print(
        f"bridge: ok (url={str(resolved_url).rstrip('/')}, "
        f"target={target_host}:{target_port})"
    )

    if selected is None:
        print(f"blender: unreachable ({target_host}:{target_port})")
        print(
            "hint: 确认 Blender GUI 已打开、Blender CLI Bridge 插件已启用且 server 在运行"
            "（3D 视口 N → Blender CLI → Start Server，端口 19876）"
        )
        return 3

    host, port = selected.get("host"), selected.get("port")
    if state == "ready":
        details = []
        if selected.get("blender_version"):
            details.append(f"version={selected['blender_version']}")
        if selected.get("scene_name") is not None:
            details.append(f"scene={selected['scene_name']}")
        suffix = f" ({', '.join(details)})" if details else ""
        print(f"blender: ready{suffix}")
        connected = "yes" if selected.get("connected") else "no"
        print(
            f"  connected={connected}, busy=no, commands={selected.get('command_count', 0)}"
        )
    elif state == "busy":
        print("blender: busy — 有命令正在 Blender 主线程执行，不可强制取消，请稍后再次查询 status")
        in_flight_text = _format_in_flight(selected.get("in_flight"))
        if in_flight_text:
            print(f"  in_flight: {in_flight_text}")
    elif state == "unreachable":
        print(f"blender: unreachable ({host}:{port})")
        diag = selected.get("diagnostics") if isinstance(selected.get("diagnostics"), dict) else None
        if diag:
            print(f"diagnosis [{diag.get('code')}]: {diag.get('message')}")
            m_status = diag.get("matching_status") if isinstance(diag.get("matching_status"), dict) else {}
            if m_status.get("last_error"):
                print(f"addon last_error: {m_status['last_error']}")
            print(f"hint: {diag.get('hint')}")
            action = diag.get("next_command") or diag.get("console_code")
            if action:
                print(f"Try: {action}")
            print(f"更多诊断: blender-cli doctor --name {_bridge_name(args)}")
        else:
            print(
                "hint: 确认 Blender GUI 已打开、Blender CLI Bridge 插件已启用且 server 在运行"
                f"（3D 视口 N → Blender CLI → Start Server，端口 {port}）；可执行 blender-cli doctor 查看诊断"
            )
    else:
        print(f"blender: {state} ({host}:{port}, connected={'yes' if selected.get('connected') else 'no'})")
        if not args.probe:
            print("hint: 当前使用 --no-probe 仅查询 bridge 内存状态；去掉 --no-probe 可主动探测 Blender 插件。")
    return exit_code


def _read_exec_code(args: argparse.Namespace) -> str | None:
    if args.file is not None:
        try:
            return Path(args.file).expanduser().read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"Error: cannot read code file {args.file}: {exc}", file=sys.stderr)
            return None

    code = args.code
    if code is not None and code != "-":
        return code

    try:
        is_tty = sys.stdin.isatty()
    except (AttributeError, OSError):
        is_tty = False
    if code == "-" or not is_tty:
        try:
            return sys.stdin.read()
        except (OSError, ValueError) as exc:
            print(f"Error: cannot read code from stdin: {exc}", file=sys.stderr)
            return None

    print("Usage: blender-cli exec [CODE] | blender-cli exec -f script.py | blender-cli exec <<'EOF'", file=sys.stderr)
    print("  import bpy; print(bpy.context.scene.name)", file=sys.stderr)
    print("  EOF", file=sys.stderr)
    return None


def _cmd_exec(args: argparse.Namespace) -> int:
    code = _read_exec_code(args)
    if code is None:
        return 2
    if not code.strip():
        print("Error: code must not be empty", file=sys.stderr)
        return 2
    if args.timeout is not None and args.timeout <= 0:
        print("Error: --timeout must be greater than 0", file=sys.stderr)
        return 2

    body: dict[str, Any] = {
        "code": code,
        "max_output_chars": args.max_chars,
        "no_wait": bool(args.no_wait),
    }
    if args.timeout is not None:
        body["timeout"] = args.timeout

    payload, exit_code = _http_call(
        args, "POST", "/v1/exec", json_body=body, business_timeout=args.timeout
    )
    if payload is None:
        return exit_code

    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if result.get("success") is True else 1

    stdout_text = result.get("stdout") or ""
    stderr_text = result.get("stderr") or ""
    if stdout_text:
        sys.stdout.write(stdout_text)
        sys.stdout.flush()
    if stderr_text:
        sys.stderr.write(stderr_text)
        if not str(stderr_text).endswith("\n"):
            sys.stderr.write("\n")
        sys.stderr.flush()
    if result.get("truncated"):
        print("[note] 输出已按 max_output_chars 截断", file=sys.stderr)

    if result.get("success") is True:
        if not stdout_text:
            print("ok (no stdout output)", file=sys.stderr)
        return 0

    exc = result.get("exception") if isinstance(result.get("exception"), dict) else {}
    exc_type = exc.get("type") or "Error"
    exc_message = exc.get("message") or ""
    print(f"PythonError ({exc_type}): {exc_message}", file=sys.stderr)
    tb = exc.get("traceback")
    if tb:
        sys.stderr.write(str(tb))
        if not str(tb).endswith("\n"):
            sys.stderr.write("\n")
    return 1


def _cmd_scene(args: argparse.Namespace) -> int:
    body = {"limit": args.limit, "name_contains": args.filter, "timeout": args.timeout}
    payload, exit_code = _http_call(
        args, "POST", "/v1/scene", json_body=body, business_timeout=args.timeout
    )
    if payload is None:
        return exit_code
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(payload.get("result", {}), ensure_ascii=False, indent=2))
    return 0


def _cmd_shot(args: argparse.Namespace) -> int:
    if args.out:
        target = Path(args.out).expanduser().resolve()
    else:
        filename = f"shot-{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:6]}.png"
        target = (Path.cwd() / ".blender_shots" / filename).resolve()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"Error: cannot create screenshot directory {target.parent}: {exc}", file=sys.stderr)
        return 2

    body = {"filepath": str(target), "max_size": args.max_size, "timeout": args.timeout}
    payload, exit_code = _http_call(
        args, "POST", "/v1/screenshot", json_body=body, business_timeout=args.timeout
    )
    if payload is None:
        return exit_code
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    result = payload.get("result") if isinstance(payload.get("result"), dict) else {}
    final_path = result.get("filepath") or str(target)
    print(final_path)
    print(
        f"[shot] {result.get('width', '?')}x{result.get('height', '?')} "
        f"({result.get('method', '?')}, {payload.get('elapsed_ms', 0)}ms)",
        file=sys.stderr,
    )
    return 0


def _cmd_call(args: argparse.Namespace) -> int:
    raw = args.params
    if args.params_file is not None:
        try:
            raw = Path(args.params_file).expanduser().read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            print(f"Error: cannot read --params-file: {exc}", file=sys.stderr)
            return 2
    try:
        params = json.loads(raw)
    except json.JSONDecodeError as exc:
        print(f"Error: invalid JSON params: {exc}", file=sys.stderr)
        return 2
    if not isinstance(params, dict):
        print("Error: params must be a JSON object", file=sys.stderr)
        return 2
    if not COMMAND_TYPE_RE.fullmatch(args.command_type):
        print("Error: TYPE must match ^[a-z_]{1,40}$", file=sys.stderr)
        return 2

    body = {"type": args.command_type, "params": params, "timeout": args.timeout}
    payload, exit_code = _http_call(
        args, "POST", "/v1/command", json_body=body, business_timeout=args.timeout
    )
    if payload is None:
        return exit_code
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(payload.get("result", {}), ensure_ascii=False, indent=2))
    return 0


def _cmd_logs(args: argparse.Namespace) -> int:
    name = _bridge_name(args)
    if not NAME_RE.fullmatch(name):
        print(f"Error: invalid --name {name!r}", file=sys.stderr)
        return 2
    if args.lines <= 0:
        print("Error: -n/--lines must be a positive integer", file=sys.stderr)
        return 2
    path = _log_path(name)
    if not path.is_file():
        print(f"No bridge log file found at {path}", file=sys.stderr)
        return 0
    for line in _tail_file(path, args.lines):
        sys.stdout.write(line)
    return 0


def _default_addons_base() -> Path:
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Blender"
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA")
        base = Path(appdata) if appdata else home / "AppData" / "Roaming"
        return base / "Blender Foundation" / "Blender"
    return home / ".config" / "blender"


def _version_key(path: Path) -> tuple[int, ...]:
    parts = re.findall(r"\d+", path.name)
    return tuple(int(p) for p in parts) if parts else (0,)


def _find_platform_addons_dir() -> tuple[Path | None, list[Path]]:
    base = _default_addons_base()
    version_dirs: list[Path] = []
    if base.is_dir():
        for child in base.iterdir():
            if child.is_dir() and re.fullmatch(r"\d+\.\d+(?:\.\d+)?", child.name):
                version_dirs.append(child)
    version_dirs.sort(key=_version_key, reverse=True)
    if version_dirs:
        return version_dirs[0] / "scripts" / "addons", version_dirs
    return None, version_dirs


def _print_manual_install_guide(source_path: Path, reason: str) -> None:
    print(f"Error: {reason}", file=sys.stderr)
    print("请手动在 Blender 中安装插件：", file=sys.stderr)
    print("  1. 打开 Blender → Edit → Preferences → Add-ons。", file=sys.stderr)
    print("  2. 点击右上角 Install...（或 Install from Disk...）。", file=sys.stderr)
    print(f"  3. 选择文件: {source_path}", file=sys.stderr)
    print('  4. 搜索 “Blender CLI”，勾选启用 “Interface: Blender CLI Bridge”，并点击 Save Preferences。', file=sys.stderr)


def _write_addon_state_pointer(addons_dir: Path) -> None:
    state_dir = str(runtime_dir(create=True))
    pointer = addons_dir / diagnostics.STATE_POINTER_FILENAME
    tmp = pointer.with_name(f"{pointer.name}.{os.getpid()}.tmp")
    tmp.write_text(state_dir + "\n", encoding="utf-8")
    os.replace(tmp, pointer)


def _cmd_install_addon(args: argparse.Namespace) -> int:
    source = resources.files("blender_cli.addon_pkg").joinpath("blender_cli_addon.py")
    source_path = Path(str(source)).resolve()
    if args.print_path:
        print(source_path)
        return 0

    explicit_dir = args.addons_dir or os.environ.get("BLENDER_ADDONS_DIR")
    if explicit_dir:
        addons_dir = Path(explicit_dir).expanduser()
        if not addons_dir.is_dir():
            _print_manual_install_guide(
                source_path, f"指定的 addons 目录不存在或不是目录: {addons_dir}"
            )
            return 2
    else:
        addons_dir, _ = _find_platform_addons_dir()
        if addons_dir is None:
            _print_manual_install_guide(
                source_path, f"未找到已存在的 Blender 用户版本目录 ({_default_addons_base()})"
            )
            return 2

    try:
        addons_dir.mkdir(parents=True, exist_ok=True)
        _write_addon_state_pointer(addons_dir)
        dest = addons_dir / "blender_cli_addon.py"
        if dest.exists() and args.no_overwrite:
            print(f"Skipped (already exists, --no-overwrite): {dest}")
            return 0

        data = source.read_bytes()
        tmp_dest = dest.with_name(f"{dest.name}.{os.getpid()}.tmp")
        try:
            tmp_dest.write_bytes(data)
            os.replace(tmp_dest, dest)
        finally:
            with contextlib.suppress(OSError):
                if tmp_dest.exists():
                    tmp_dest.unlink()
    except OSError as exc:
        print(f"Error: failed to install addon into {addons_dir}: {exc}", file=sys.stderr)
        return 2

    print(f"Addon installed to: {dest}")
    print(f"State dir linked for plugin diagnostics: {runtime_dir(create=False)}")
    print(
        "请打开 Blender → Edit → Preferences → Add-ons，搜索 “Blender CLI”，"
        "勾选启用 “Interface: Blender CLI Bridge”，并保存偏好（Save Preferences）使其下次自动启动。"
    )
    print(
        "若本次是覆盖更新插件文件：请重启 Blender，或在 Add-ons 里取消勾选再重新勾选以加载新代码"
        "（仅面板 Stop/Start 不会重载 Python 模块；只改端口才用 Stop/Start）。"
    )
    return 0


def _copy_traversable_dir(src: Any, dst: Path) -> list[Path]:
    dst.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for entry in sorted(src.iterdir(), key=lambda item: item.name):
        target = dst / entry.name
        if entry.is_dir():
            written.extend(_copy_traversable_dir(entry, target))
        elif entry.is_file():
            data = entry.read_bytes()
            tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
            try:
                tmp.write_bytes(data)
                os.replace(tmp, target)
            finally:
                with contextlib.suppress(OSError):
                    if tmp.exists():
                        tmp.unlink()
            written.append(target)
    return written


def _cmd_install_skills(args: argparse.Namespace) -> int:
    source = resources.files("blender_cli").joinpath("resources/skills/blender")
    if not source.is_dir() or not source.joinpath("SKILL.md").is_file():
        print(
            "Error: packaged blender skill is missing from this installation; please reinstall blender-cli-bridge.",
            file=sys.stderr,
        )
        return 2

    if args.skills_dir:
        skills_root = Path(args.skills_dir).expanduser().resolve()
    else:
        project_root = (
            Path(args.project_dir).expanduser().resolve() if args.project_dir else Path.cwd()
        )
        skills_root = project_root / ".agents" / "skills"

    target_dir = skills_root / "blender"
    target_entry = target_dir / "SKILL.md"
    if args.no_overwrite and target_entry.exists():
        print(f"Skipped (already exists, --no-overwrite): {target_entry}")
        return 0

    try:
        _copy_traversable_dir(source, target_dir)
    except OSError as exc:
        print(f"Error: failed to install skill into {target_dir}: {exc}", file=sys.stderr)
        return 2

    print(f"Skill 'blender' installed to: {target_dir}")
    print(f"  entry: {target_entry}")
    print("提示：若当前 agent 会话已经在运行，重新加载 skills 或新开一个会话即可识别该技能。")
    return 0


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--name", default=argparse.SUPPRESS, help="Bridge instance name (default: default or BLENDER_BRIDGE_NAME).")
    parser.add_argument("--url", default=argparse.SUPPRESS, help="Explicit bridge URL override (advanced debugging).")
    parser.add_argument("--token", default=argparse.SUPPRESS, help="Bearer token override (or BLENDER_BRIDGE_TOKEN).")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    _add_common_options(common)

    parser = argparse.ArgumentParser(
        prog="blender-cli",
        description="Command-line client for controlling a running Blender GUI session.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    _add_common_options(parser)
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_install = sub.add_parser("install-addon", help="Install the Blender addon file into Blender's addons directory.")
    p_install.add_argument("--addons-dir", default=None)
    p_install.add_argument("--no-overwrite", action="store_true")
    p_install.add_argument("--print-path", action="store_true")
    p_install.set_defaults(func=_cmd_install_addon)

    p_skills = sub.add_parser(
        "install-skills",
        help="Install the bundled agent skill into a project's .agents/skills directory.",
    )
    skills_target = p_skills.add_mutually_exclusive_group()
    skills_target.add_argument(
        "--project-dir",
        default=None,
        help="Project root directory (defaults to current working directory).",
    )
    skills_target.add_argument(
        "--skills-dir",
        default=None,
        help="Direct skills root directory (e.g. ~/.agents/skills or ~/.claude/skills).",
    )
    p_skills.add_argument("--no-overwrite", action="store_true")
    p_skills.set_defaults(func=_cmd_install_skills)

    p_up = sub.add_parser("up", parents=[common], help="Start (idempotently) a detached background bridge server.")
    p_up.add_argument("--port", type=int, default=None)
    p_up.add_argument("--blender-host", default="127.0.0.1")
    p_up.add_argument("--blender-port", type=int, default=None)
    p_up.add_argument("--restart", action="store_true", help="Restart an already-running bridge.")
    p_up.add_argument("--tmux", action="store_true", help="Run bridge inside a tmux session instead of detached Popen.")
    p_up.add_argument(
        "--ensure-addon",
        action="store_true",
        help="Also install/update the Blender addon file into Blender's addons directory.",
    )
    p_up.set_defaults(func=_cmd_up)

    p_down = sub.add_parser("down", parents=[common], help="Stop the bridge server cleanly.")
    p_down.set_defaults(func=_cmd_down)

    p_doctor = sub.add_parser("doctor", parents=[common], help="Diagnose bridge and Blender addon connectivity.")
    p_doctor.add_argument("--json", action="store_true")
    p_doctor.add_argument("--blender-host", default=None)
    p_doctor.add_argument("--blender-port", type=int, default=None)
    p_doctor.set_defaults(func=_cmd_doctor)

    p_status = sub.add_parser("status", parents=[common], help="Show bridge and Blender status (non-blocking).")
    p_status.add_argument("--json", action="store_true")
    probe_group = p_status.add_mutually_exclusive_group()
    probe_group.add_argument("--probe", dest="probe", action="store_true", help="Actively ping Blender (default).")
    probe_group.add_argument("--no-probe", dest="probe", action="store_false", help="Read bridge memory state only.")
    p_status.set_defaults(probe=True, func=_cmd_status)

    p_exec = sub.add_parser("exec", parents=[common], help="Execute Python code in Blender's main thread.")
    p_exec.add_argument("code", nargs="?", default=None, help="Python code, or '-' to read stdin.")
    p_exec.add_argument("-f", "--file", default=None, help="Read Python code from a UTF-8 file.")
    p_exec.add_argument("--timeout", type=float, default=None, help="Business timeout in seconds (bridge default 120).")
    p_exec.add_argument("--max-chars", type=int, default=20000, help="Max characters per output stream (100..200000).")
    p_exec.add_argument("--no-wait", action="store_true", help="Fail with 409 immediately if Blender is busy.")
    p_exec.add_argument("--json", action="store_true")
    p_exec.set_defaults(func=_cmd_exec)

    p_scene = sub.add_parser("scene", parents=[common], help="Print a structured scene summary.")
    p_scene.add_argument("--limit", type=int, default=50)
    p_scene.add_argument("--filter", default="", help="Case-insensitive object name filter.")
    p_scene.add_argument("--timeout", type=float, default=15.0)
    p_scene.add_argument("--json", action="store_true")
    p_scene.set_defaults(func=_cmd_scene)

    p_shot = sub.add_parser("shot", parents=[common], help="Capture a viewport screenshot to a PNG file.")
    p_shot.add_argument("--out", default=None)
    p_shot.add_argument("--max-size", type=int, default=1000)
    p_shot.add_argument("--timeout", type=float, default=30.0)
    p_shot.add_argument("--json", action="store_true")
    p_shot.set_defaults(func=_cmd_shot)

    p_call = sub.add_parser("call", parents=[common], help="Call a bridge command type directly.")
    p_call.add_argument("command_type", metavar="TYPE")
    params_group = p_call.add_mutually_exclusive_group()
    params_group.add_argument("--params", default="{}", help="JSON object of parameters (default: '{}').")
    params_group.add_argument("--params-file", default=None)
    p_call.add_argument("--timeout", type=float, default=30.0)
    p_call.add_argument("--json", action="store_true")
    p_call.set_defaults(func=_cmd_call)

    p_logs = sub.add_parser("logs", parents=[common], help="Print the tail of a bridge server log.")
    p_logs.add_argument("-n", "--lines", type=int, default=100)
    p_logs.set_defaults(func=_cmd_logs)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    for attr in ("name", "url", "token"):
        if not hasattr(args, attr):
            setattr(args, attr, None)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("\nInterrupted by user.", file=sys.stderr)
        return 130
    except OSError as exc:
        hint = (
            f"检查当前项目目录和状态目录是否可写（当前状态目录: {runtime_dir(create=False)}；"
            f"也可用环境变量 {STATE_DIR_ENV} 指定一个可写目录）。"
        )
        payload = {
            "ok": False,
            "error": {
                "code": "LOCAL_FS_ERROR",
                "message": f"{type(exc).__name__}: {exc}",
                "hint": hint,
            },
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"Error [LOCAL_FS_ERROR]: {type(exc).__name__}: {exc}", file=sys.stderr)
            print(f"Hint: {hint}", file=sys.stderr)
        return 5
    except Exception as exc:
        payload = {
            "ok": False,
            "error": {
                "code": "CLI_INTERNAL_ERROR",
                "message": f"{type(exc).__name__}: {exc}",
                "hint": "可执行 blender-cli doctor 或 blender-cli logs 进一步排查。",
            },
        }
        if getattr(args, "json", False):
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"Error [CLI_INTERNAL_ERROR]: {type(exc).__name__}: {exc}", file=sys.stderr)
            print("Hint: 可执行 blender-cli doctor 或 blender-cli logs 进一步排查。", file=sys.stderr)
        return 9


if __name__ == "__main__":
    raise SystemExit(main())
