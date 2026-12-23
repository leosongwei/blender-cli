# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import argparse
import atexit
import contextlib
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import socket
import sys
import time
from pathlib import Path
from typing import Any

from .bridge import create_app
from .upstream import UpstreamPool

NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
PROJECT_STATE_DIRNAME = ".blender_cli"
STATE_DIR_ENV = "BLENDER_CLI_STATE_DIR"


def runtime_dir(create: bool = False, override: str | Path | None = None) -> Path:
    """Resolve the bridge runtime directory without touching disk on reads.

    Defaults to the project's `.blender_cli/` directory (found upward from cwd),
    which stays on the shared project mount inside file sandboxes.
    """
    explicit = override or os.environ.get(STATE_DIR_ENV)
    if explicit:
        directory = Path(explicit).expanduser().resolve()
    else:
        cwd = Path.cwd().resolve()
        directory = None
        for base in (cwd, *cwd.parents):
            candidate = base / PROJECT_STATE_DIRNAME
            if candidate.is_dir():
                directory = candidate
                break
        if directory is None:
            directory = cwd / PROJECT_STATE_DIRNAME
    if create:
        directory.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)
        if not os.access(directory, os.W_OK):
            raise PermissionError(f"Runtime directory is not writable: {directory}")
    return directory


def state_file_path(name: str, create_dir: bool = False) -> Path:
    if not NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid bridge name: {name!r}")
    return runtime_dir(create=create_dir) / f"{name}.json"


def log_file_path(name: str) -> Path:
    if not NAME_RE.fullmatch(name):
        raise ValueError(f"Invalid bridge name: {name!r}")
    return runtime_dir(create=False) / f"{name}.log"


def write_state_file(name: str, state: dict[str, Any]) -> Path:
    final_path = state_file_path(name, create_dir=True)
    tmp_path = final_path.with_name(f"{final_path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            with contextlib.suppress(OSError):
                os.fchmod(handle.fileno(), 0o600)
            json.dump(state, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, final_path)
    finally:
        with contextlib.suppress(OSError):
            if tmp_path.exists():
                tmp_path.unlink()
    return final_path


def read_state_file(name: str) -> dict[str, Any] | None:
    try:
        path = state_file_path(name)
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError, json.JSONDecodeError):
        return None


def cleanup_state_file(name: str, pid: int | None = None) -> bool:
    try:
        path = state_file_path(name)
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        if pid is not None and (not isinstance(data, dict) or data.get("pid") != pid):
            return False
        path.unlink(missing_ok=True)
        return True
    except (OSError, ValueError, json.JSONDecodeError):
        return False


def _is_loopback_host(host: str) -> bool:
    candidate = "127.0.0.1" if host.lower() == "localhost" else host
    try:
        return ipaddress.ip_address(candidate).is_loopback
    except ValueError:
        return False


def _url_host(host: str) -> str:
    if host in ("0.0.0.0", "::", ""):
        return "127.0.0.1"
    if ":" in host and not host.startswith("["):
        return f"[{host}]"
    return host


def _preallocate_port(host: str, port: int) -> int:
    if port != 0:
        return port
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.bind((host, 0))
        return int(sock.getsockname()[1])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="blender-cli-server",
        description="Local HTTP bridge server between blender-cli and the Blender addon.",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18976)
    parser.add_argument("--name", default="default")
    parser.add_argument("--blender-host", default="127.0.0.1")
    parser.add_argument("--blender-port", type=int, default=19876)
    parser.add_argument(
        "--token",
        default=os.environ.get("BLENDER_BRIDGE_TOKEN") or None,
        help="Bearer token (defaults to BLENDER_BRIDGE_TOKEN or a random token).",
    )
    parser.add_argument("--default-timeout", type=float, default=120.0)
    parser.add_argument("--max-timeout", type=float, default=600.0)
    parser.add_argument("--log-file", default=None)
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--allow-remote", action="store_true")
    return parser


def _validate_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    if not NAME_RE.fullmatch(args.name):
        parser.error("--name must match ^[A-Za-z0-9_-]{1,40}$")
    if not (0 <= args.port <= 65535):
        parser.error("--port must be between 0 and 65535")
    if not (1 <= args.blender_port <= 65535):
        parser.error("--blender-port must be between 1 and 65535")
    if args.default_timeout <= 0 or args.max_timeout <= 0:
        parser.error("--default-timeout and --max-timeout must be greater than 0")
    if not _is_loopback_host(args.host) and not args.allow_remote:
        parser.error("--host must be loopback unless --allow-remote is explicitly given")
    host = "127.0.0.1" if args.host.lower() == "localhost" else args.host
    return host


def _configure_logging(log_file: str | None) -> logging.Logger:
    logger = logging.getLogger("blender_cli.server")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    stderr_handler = logging.StreamHandler(sys.stderr)
    stderr_handler.setFormatter(formatter)
    logger.addHandler(stderr_handler)
    if log_file:
        Path(log_file).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(Path(log_file).expanduser().resolve(), encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    return logger


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    host = _validate_args(parser, args)
    if args.state_dir:
        os.environ[STATE_DIR_ENV] = str(Path(args.state_dir).expanduser().resolve())
    token = args.token or secrets.token_urlsafe(32)
    started_at = time.time()
    logger = _configure_logging(args.log_file)

    try:
        bound_port = _preallocate_port(host, args.port)
    except OSError as exc:
        print(f"Error: cannot allocate HTTP port on {host}: {exc}", file=sys.stderr)
        return 8

    pool = UpstreamPool(
        default_blender=(args.blender_host, args.blender_port),
        default_timeout=args.default_timeout,
        max_timeout=args.max_timeout,
    )

    def cleanup_own_state() -> None:
        cleanup_state_file(args.name, os.getpid())

    app = create_app(
        pool=pool,
        token=token,
        name=args.name,
        blender_host=args.blender_host,
        blender_port=args.blender_port,
        default_timeout=args.default_timeout,
        max_timeout=args.max_timeout,
        started_at=started_at,
        state_dir=str(runtime_dir(create=False)),
        cleanup_callback=cleanup_own_state,
        exit_fn=os._exit,
    )

    url = f"http://{_url_host(host)}:{bound_port}"
    state = {
        "name": args.name,
        "url": url,
        "host": host,
        "port": bound_port,
        "pid": os.getpid(),
        "token": token,
        "blender_host": args.blender_host,
        "blender_port": args.blender_port,
        "started_at": started_at,
        "state_dir": str(runtime_dir(create=False)),
        "project_dir": str(Path.cwd().resolve()),
    }

    try:
        write_state_file(args.name, state)
    except OSError as exc:
        print(f"Error: cannot write state file for {args.name!r}: {exc}", file=sys.stderr)
        pool.close_all()
        return 8

    cleaned = False

    def cleanup_once() -> None:
        nonlocal cleaned
        if cleaned:
            return
        cleaned = True
        with contextlib.suppress(Exception):
            pool.close_all()
        cleanup_own_state()

    def _on_signal(signum, _frame):
        raise KeyboardInterrupt(f"received signal {signum}")

    previous_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(ValueError):
            previous_handlers[sig] = signal.signal(sig, _on_signal)

    atexit.register(cleanup_once)
    logger.info(
        "Starting bridge name=%s url=%s target=%s:%s pid=%s",
        args.name,
        url,
        args.blender_host,
        args.blender_port,
        os.getpid(),
    )

    exit_code = 0
    try:
        app.run(host=host, port=bound_port, threaded=True, debug=False, use_reloader=False)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        logger.error("Bridge server failed: %s: %s", type(exc).__name__, exc)
        print(f"Error: bridge server failed on {host}:{bound_port}: {exc}", file=sys.stderr)
        exit_code = 8
    finally:
        cleanup_once()
        logger.info("Bridge server stopped name=%s", args.name)
        for sig, handler in previous_handlers.items():
            with contextlib.suppress(ValueError):
                signal.signal(sig, handler)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
