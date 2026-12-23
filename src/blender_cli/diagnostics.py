# SPDX-License-Identifier: GPL-3.0-or-later

"""Local diagnostics for bridge + Blender addon reachability.

Pure stdlib, read-only outside the project runtime dir: safe inside sandboxes with
read-only root and never writes outside the project directory.
"""

from __future__ import annotations

import json
import os
import socket
import time
import uuid
from pathlib import Path
from typing import Any

PROC_ROOT_ENV = "BLENDER_CLI_PROC_ROOT"
START_CONSOLE_CODE = "import bpy; bpy.ops.blender_cli.start_server()"
STATE_POINTER_FILENAME = "blender_cli_state_dir.txt"


def is_pid_alive(pid: Any) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # Zombie processes still have a pid table entry and answer kill(pid, 0), but do no work.
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        rparen = stat_text.rfind(")")
        if rparen >= 0 and stat_text[rparen + 1 :].strip().startswith("Z"):
            return False
    except OSError:
        pass
    return True


def is_bridge_server_pid(pid: Any, proc_root: Path | None = None) -> bool:
    """Verify pid is alive and, where cmdline is readable, is our bridge server."""
    if not is_pid_alive(pid):
        return False
    root = proc_root or Path(os.environ.get(PROC_ROOT_ENV) or "/proc")
    cmdline_path = root / str(pid) / "cmdline"
    try:
        raw = cmdline_path.read_bytes()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    text = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace")
    return "blender_cli.server" in text


def read_state_pointer(addon_py_path: Path) -> Path | None:
    """Read the project .blender_cli path recorded next to an installed addon."""
    pointer = addon_py_path.parent / STATE_POINTER_FILENAME
    try:
        text = pointer.read_text(encoding="utf-8").strip()
        return Path(text).expanduser() if text else None
    except OSError:
        return None


def installed_addon_files() -> list[Path]:
    override_root = os.environ.get("BLENDER_CLI_ADDON_INSTALL_ROOT")
    if override_root:
        root = Path(override_root).expanduser()
        found: list[Path] = []
        try:
            for ver in sorted(root.iterdir()):
                candidate = ver / "scripts" / "addons" / "blender_cli_addon.py"
                if candidate.is_file():
                    found.append(candidate)
        except OSError:
            pass
        return found

    home = Path.home()
    roots = [
        home / ".config" / "blender",
        home / "Library" / "Application Support" / "Blender",
        home / ".var" / "app" / "com.valvesoftware.Steam" / "config" / "blender",
        home / ".var" / "app" / "org.blender.Blender" / "config" / "blender",
    ]
    appdata = os.environ.get("APPDATA")
    if appdata:
        roots.append(Path(appdata) / "Blender Foundation" / "Blender")
    found = []
    for root in roots:
        try:
            if not root.is_dir():
                continue
            for ver in sorted(root.iterdir()):
                candidate = ver / "scripts" / "addons" / "blender_cli_addon.py"
                if candidate.is_file():
                    found.append(candidate)
        except OSError:
            continue
    return found


def addon_status_dirs(primary_state_dir: Path) -> list[Path]:
    """Project-local status directories to read, deduplicated and read-only."""
    dirs: list[Path] = []
    candidates = [primary_state_dir]
    for addon_path in installed_addon_files():
        pointed = read_state_pointer(addon_path)
        if pointed is not None:
            candidates.append(pointed)
    for directory in candidates:
        resolved = directory.expanduser()
        if resolved not in dirs:
            dirs.append(resolved)
    return dirs


def read_addon_statuses(
    port: int | None = None,
    state_dirs: list[Path] | None = None,
) -> list[dict[str, Any]]:
    dirs = state_dirs if state_dirs is not None else addon_status_dirs(_default_state_dir())
    entries: list[dict[str, Any]] = []
    seen_files: set[Path] = set()
    for directory in dirs:
        try:
            paths = sorted(directory.glob("addon-*.json"))
        except OSError:
            continue
        for path in paths:
            if path in seen_files:
                continue
            seen_files.add(path)
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            if port is not None and data.get("port") != port:
                continue
            pid = data.get("pid")
            updated_at = data.get("updated_at")
            entry = dict(data)
            entry["status_file"] = str(path)
            entry["pid_alive"] = is_pid_alive(pid)
            entry["age_sec"] = (
                round(max(0.0, time.time() - updated_at), 1)
                if isinstance(updated_at, (int, float))
                else None
            )
            entries.append(entry)
    entries.sort(
        key=lambda item: (
            bool(item.get("pid_alive")),
            bool(item.get("listening") or item.get("running")),
            float(item.get("updated_at") or 0.0),
        ),
        reverse=True,
    )
    return entries


def _default_state_dir() -> Path:
    from .server import runtime_dir

    return runtime_dir(create=False)


def find_blender_processes(proc_root: Path | None = None) -> list[dict[str, Any]]:
    root = proc_root or Path(os.environ.get(PROC_ROOT_ENV) or "/proc")
    procs: list[dict[str, Any]] = []
    try:
        dirs = [p for p in root.iterdir() if p.name.isdigit()]
    except OSError:
        return procs
    for pdir in dirs:
        try:
            raw = (pdir / "cmdline").read_bytes()
        except OSError:
            continue
        argv = [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]
        if not argv:
            continue
        exe_name = Path(argv[0]).name.lower()
        if exe_name not in ("blender", "blender.exe", "blender-bin"):
            continue
        background = any(arg in ("-b", "--background") for arg in argv[1:])
        procs.append(
            {
                "pid": int(pdir.name),
                "executable": argv[0],
                "background": background,
            }
        )
    procs.sort(key=lambda item: item["pid"])
    return procs


def send_addon_command(
    host: str, port: int, cmd_type: str, params: dict[str, Any] | None = None, timeout: float = 0.3
) -> dict[str, Any]:
    """One-shot NDJSON round trip to the addon. Pure probe; never retries or raises."""
    deadline = time.monotonic() + timeout
    req_id = f"diag-{uuid.uuid4().hex[:8]}"
    payload = (
        json.dumps({"id": req_id, "type": cmd_type, "params": params or {}}, ensure_ascii=False) + "\n"
    ).encode("utf-8")
    sock = None
    try:
        sock = socket.create_connection((host, int(port)), timeout=min(timeout, 0.5))
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(timeout)
        sock.sendall(payload)
        buf = bytearray()
        while True:
            idx = buf.find(b"\n")
            if idx >= 0:
                line = bytes(buf[:idx])
                resp = json.loads(line.decode("utf-8"))
                if not isinstance(resp, dict) or resp.get("id") != req_id:
                    return {"reachable": True, "protocol_match": False, "error": "response id mismatch"}
                if resp.get("ok") is True and isinstance(resp.get("result"), dict):
                    return {"reachable": True, "protocol_match": True, "ok": True, "result": resp["result"]}
                return {
                    "reachable": True,
                    "protocol_match": True,
                    "ok": False,
                    "error": resp.get("error") if isinstance(resp.get("error"), dict) else {},
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"reachable": True, "protocol_match": False, "error": "response timeout"}
            sock.settimeout(max(0.01, remaining))
            chunk = sock.recv(65536)
            if not chunk:
                return {"reachable": True, "protocol_match": False, "error": "connection closed early"}
            buf.extend(chunk)
            if len(buf) > 4 * 1024 * 1024:
                return {"reachable": True, "protocol_match": False, "error": "response too large"}
    except socket.timeout:
        return {"reachable": True, "protocol_match": False, "error": "response timeout"}
    except OSError as exc:
        return {"reachable": False, "protocol_match": False, "error": str(exc)}
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


def tcp_port_open(host: str, port: int, timeout: float = 0.4) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True, ""
    except OSError as exc:
        return False, str(exc)


def _brief_instance(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "pid": item.get("pid"),
        "port": item.get("port"),
        "running": bool(item.get("running")),
        "listening": bool(item.get("listening")),
        "user_stopped": bool(item.get("user_stopped")),
        "last_error": item.get("last_error") or "",
        "age_sec": item.get("age_sec"),
    }


def summarize_target(
    host: str = "127.0.0.1",
    port: int = 19876,
    *,
    state_dir: Path | None = None,
    proc_root: Path | None = None,
    probe_tcp: bool = False,
) -> dict[str, Any]:
    port = int(port)
    dirs = addon_status_dirs(state_dir) if state_dir is not None else addon_status_dirs(_default_state_dir())
    matching = [item for item in read_addon_statuses(port=port, state_dirs=dirs) if item["pid_alive"]]
    other_live_listening = [
        item
        for item in read_addon_statuses(port=None, state_dirs=dirs)
        if item["pid_alive"]
        and item.get("port") != port
        and (item.get("listening") or item.get("running"))
    ]
    procs = find_blender_processes(proc_root=proc_root)
    gui_procs = [p for p in procs if not p["background"]]
    addon_paths = installed_addon_files()

    tcp_probe: dict[str, Any] | None = None
    live_query: dict[str, Any] | None = None
    if probe_tcp:
        ping = send_addon_command(host, port, "ping", {}, timeout=0.3)
        tcp_probe = ping
        if ping.get("reachable") and ping.get("protocol_match") and ping.get("ok"):
            query = send_addon_command(host, port, "server_status", {}, timeout=0.5)
            if query.get("ok") and isinstance(query.get("result"), dict):
                res = query["result"]
                if "listening" in res or "running" in res:
                    live_query = res

    code = ""
    message = ""
    hint = ""
    next_command: str | None = None
    console_code: str | None = None
    primary: dict[str, Any] | None = matching[0] if matching else None

    if live_query is not None:
        # Live in-memory status from addon itself is freshest and authoritative.
        primary = dict(live_query)
        if isinstance(live_query.get("blender_pid"), int):
            primary["pid"] = live_query["blender_pid"]

    if live_query is not None:
        last_error = str(live_query.get("last_error") or "")
        if live_query.get("listening") or live_query.get("running"):
            code = "ADDON_HEALTHY"
            message = f"插件在线且正在监听（{host}:{port}）。"
            hint = "运行 blender-cli status 确认 bridge 连接即可。"
        elif live_query.get("user_stopped"):
            code = "USER_STOPPED"
            message = "插件在 Blender 中被手动停止（user_stopped=True），本次不会自动重启。"
            hint = f"在面板点 Start Server，或在 Blender Python Console 执行: {START_CONSOLE_CODE}"
            console_code = START_CONSOLE_CODE
        else:
            code = "BIND_PORT_IN_USE" if "address already in use" in last_error.lower() else "START_FAILED"
            message = f"插件未监听，last_error: {last_error or '（无，可能尚未尝试或刚被停止）'}"
            hint = f"插件会自动重试；也可在面板点 Start Server 或在 Python Console 执行: {START_CONSOLE_CODE}"
            console_code = START_CONSOLE_CODE
    elif tcp_probe is not None and tcp_probe.get("reachable") and tcp_probe.get("ok"):
        code = "ADDON_OLD_VERSION_NO_SERVER_STATUS"
        message = "端口上确实有插件响应 ping，但插件文件是旧版（不支持 server_status 诊断命令）。"
        hint = "重新执行 blender-cli install-addon 更新插件文件后重启 Blender（或重勾选插件）。"
        next_command = "blender-cli install-addon"
    elif primary is not None:
        last_error = str(primary.get("last_error") or "")
        if primary.get("listening") and primary.get("running"):
            code = "ADDON_REPORTS_LISTENING_UNREACHABLE"
            age = primary.get("age_sec")
            message = (
                f"项目目录里的插件状态文件报告正在监听（pid={primary.get('pid')}），"
                f"但当前无法连通（状态更新于 {age}s 前）。"
            )
            if last_error:
                message += f" 插件最近错误: {last_error}"
            hint = "检查 Blender 主线程是否卡死或网络命名空间是否隔离；可执行 blender-cli status 查看 busy 状态。"
        elif primary.get("user_stopped"):
            code = "USER_STOPPED"
            message = "插件在 Blender 中被手动停止（user_stopped=True），本次不会自动重启。"
            hint = f"在面板点 Start Server，或在 Blender Python Console 执行: {START_CONSOLE_CODE}"
            console_code = START_CONSOLE_CODE
        elif primary.get("auto_start") is False and not primary.get("running"):
            code = "AUTO_START_DISABLED"
            message = "插件偏好 Auto-start on Blender load 已关闭，当前服务未运行。"
            hint = f"在面板点 Start Server（或重新开启 Auto-start），或在 Python Console 执行: {START_CONSOLE_CODE}"
            console_code = START_CONSOLE_CODE
        else:
            last_lower = last_error.lower()
            is_bind_busy = any(s in last_lower for s in ("address already in use", "errno 98", "errno 48", "errno 10048"))
            code = "BIND_PORT_IN_USE" if is_bind_busy else "START_FAILED"
            attempts = primary.get("attempts", "?")
            message = (
                f"插件启动监听失败（已尝试 {attempts} 次）: {last_error or '未知原因'}"
            )
            if primary.get("next_retry_in_sec") is not None:
                message += f" 将在 {primary['next_retry_in_sec']:g}s 后自动重试。"
            if is_bind_busy:
                hint = (
                    f"端口 {port} 被占用（常见于旧 Blender 退出稍慢或另一个实例占用）。插件每 2s 会自动重试；"
                    f"若另一个实例仍在并监听其他端口，可用 blender-cli up --restart --blender-port <端口> 连接它。"
                )
            else:
                hint = f"可在面板点 Start Server 立即重试，或在 Python Console 执行: {START_CONSOLE_CODE}"
            console_code = START_CONSOLE_CODE
    elif other_live_listening:
        other = other_live_listening[0]
        other_port = int(other["port"])
        code = "PORT_MISMATCH"
        message = (
            f"检测到插件状态显示有实例监听端口 {other_port}（pid={other.get('pid')}），"
            f"而当前目标是端口 {port}。"
        )
        hint = f"执行: blender-cli up --restart --blender-port {other_port}（或把该 Blender 插件端口改回 {port}）。"
        next_command = f"blender-cli up --restart --blender-port {other_port}"
    elif tcp_probe is not None and tcp_probe.get("reachable"):
        # TCP connected but did not answer our ping as a known plugin.
        code = "PORT_OCCUPIED_OR_BUSY"
        message = f"端口 {port} 能建立 TCP 连接，但未返回插件协议响应（{tcp_probe.get('error') or '非插件协议'}）。"
        hint = f"可能端口被其他程序占用，或 Blender 主线程正忙；可执行 blender-cli status 查看是否 busy，或换端口。"
    elif procs and not gui_procs:
        code = "BACKGROUND_MODE"
        message = "检测到 Blender 以 -b/--background 后台模式运行；本插件不支持后台模式。"
        hint = "请用普通 GUI 模式启动 Blender（不要加 -b）。"
    elif gui_procs:
        if not addon_paths:
            code = "ADDON_NOT_INSTALLED"
            message = f"检测到 Blender GUI 进程正在运行（pid={gui_procs[0]['pid']}），但未找到已安装的 blender_cli_addon.py。"
            hint = "运行 blender-cli install-addon（沙箱只读拦截时用 --print-path 后从 Blender GUI Install from Disk 安装），勾选启用并 Save Preferences。"
            next_command = "blender-cli install-addon"
        else:
            code = "ADDON_NOT_ENABLED_OR_START_FAILED_UNRECORDED"
            message = (
                "Blender GUI 正在运行且插件文件已安装，但目标端口未监听，项目目录里也还没有插件状态文件"
                "（可能未勾选启用、安装的是无状态上报的旧版插件、或插件在 GUI 加载时报错）。"
            )
            hint = (
                "若尚未安装新版插件：执行 blender-cli install-addon 并在 Blender 重启/重勾选；"
                f"若已勾选仍不通，在 Blender Python Console 执行 {START_CONSOLE_CODE}，报错会直接显示在 GUI。"
            )
    else:
        code = "BLENDER_NOT_RUNNING"
        message = "未检测到正在运行的 Blender GUI 进程，目标端口也未监听。"
        hint = "请先启动 Blender GUI（不要加 -b），并确认插件已勾选启用、Start Server 已开启。"

    # Recent error history if present in live query or cached status.
    recent_errors = None
    if isinstance(primary, dict):
        recent_errors = primary.get("recent_errors")

    return {
        "code": code,
        "message": message,
        "hint": hint,
        "next_command": next_command,
        "console_code": console_code or (START_CONSOLE_CODE if live_query is not None else None),
        "target": {"host": host, "port": port},
        "tcp_probe": tcp_probe,
        "live_query": live_query is not None,
        "matching_status": primary,
        "recent_errors": recent_errors,
        "other_instances": [_brief_instance(item) for item in other_live_listening],
        "blender_processes": procs,
        "installed_addon_paths": [str(p) for p in addon_paths],
        "status_dirs_checked": [str(d) for d in dirs],
    }
