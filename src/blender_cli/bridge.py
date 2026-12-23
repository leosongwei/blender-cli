# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import hmac
import math
import os
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from flask import Flask, g, jsonify, request
from werkzeug.exceptions import HTTPException

from . import __version__
from .diagnostics import summarize_target
from .upstream import UpstreamError, UpstreamPool

COMMAND_TYPE_RE = re.compile(r"^[a-z_]{1,40}$")


def _error_body(
    code: str, message: str, hint: str | None = None, upstream_code: str | None = None
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if hint:
        error["hint"] = hint
    if upstream_code is not None:
        error["upstream_code"] = upstream_code
    return {"ok": False, "error": error}


def _bad_request(message: str, hint: str | None = None) -> tuple[Any, int]:
    return jsonify(_error_body("BAD_REQUEST", message, hint)), 400


def _truncate_text(value: Any, limit: int) -> tuple[Any, bool]:
    if not isinstance(value, str) or len(value) <= limit:
        return value, False
    total = len(value)
    return f"{value[:limit]}\n...[truncated: {total} chars total]", True


def _optional_bool(body: dict[str, Any], key: str, default: bool = False) -> bool:
    value = body.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"Field {key!r} must be a boolean.")
    return value


def _optional_timeout(
    body: dict[str, Any], default: float | None, key: str = "timeout"
) -> float | None:
    if key not in body or body[key] is None:
        return default
    value = body[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Field {key!r} must be a number.")
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"Field {key!r} must be a finite number greater than 0.")
    return value


def _optional_int(
    body: dict[str, Any], key: str, default: int, minimum: int, maximum: int, clamp: bool = True
) -> int:
    if key not in body or body[key] is None:
        return default
    value = body[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"Field {key!r} must be an integer.")
    if not clamp and not (minimum <= value <= maximum):
        raise ValueError(f"Field {key!r} must be between {minimum} and {maximum}.")
    return max(minimum, min(maximum, value))


def _target_overrides(body: dict[str, Any]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {}
    if "blender_host" in body and body["blender_host"] is not None:
        host = body["blender_host"]
        if not isinstance(host, str) or not host.strip():
            raise ValueError("Field 'blender_host' must be a non-empty string.")
        kwargs["blender_host"] = host.strip()
    if "blender_port" in body and body["blender_port"] is not None:
        port = body["blender_port"]
        if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
            raise ValueError("Field 'blender_port' must be an integer between 1 and 65535.")
        kwargs["blender_port"] = port
    return kwargs


def create_app(
    pool: UpstreamPool | None = None,
    token: str | None = None,
    *,
    name: str = "default",
    blender_host: str = "127.0.0.1",
    blender_port: int = 19876,
    default_timeout: float = 120.0,
    max_timeout: float = 600.0,
    started_at: float | None = None,
    state_dir: str | None = None,
    cleanup_callback: Callable[[], None] | None = None,
    exit_fn: Callable[[int], None] | None = None,
) -> Flask:
    if pool is None:
        pool = UpstreamPool(
            default_blender=(blender_host, int(blender_port)),
            default_timeout=default_timeout,
            max_timeout=max_timeout,
        )
    auth_token = token or "development-only-token"
    started = float(started_at if started_at is not None else time.time())

    app = Flask(__name__)
    app.config["JSON_AS_ASCII"] = False
    state = {
        "pool": pool,
        "token": auth_token,
        "name": name,
        "blender_host": blender_host,
        "blender_port": int(blender_port),
        "started_at": started,
        "state_dir": state_dir,
        "cleanup_callback": cleanup_callback,
        "exit_fn": exit_fn,
        "shutdown_lock": threading.Lock(),
        "shutting_down": False,
    }
    app.extensions["blender_cli"] = state

    @app.after_request
    def _security_headers(response):
        response.headers.pop("Access-Control-Allow-Origin", None)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.before_request
    def _authenticate():
        path = request.path or ""
        if path != "/v1" and not path.startswith("/v1/"):
            return None

        origin = request.headers.get("Origin")
        if origin is not None:
            try:
                origin_host = urlsplit(origin).hostname
            except ValueError:
                origin_host = None
            if origin_host not in ("127.0.0.1", "localhost"):
                return (
                    jsonify(_error_body("FORBIDDEN", "Cross-origin requests are not allowed.")),
                    403,
                )

        expected = f"Bearer {auth_token}".encode("utf-8")
        supplied = request.headers.get("Authorization", "").encode("utf-8")
        if not hmac.compare_digest(supplied, expected):
            return (
                jsonify(
                    _error_body("UNAUTHORIZED", "Invalid or missing bearer token.")
                ),
                401,
            )
        return None

    @app.get("/healthz")
    def healthz():
        return jsonify(
            {
                "ok": True,
                "service": "blender-cli-server",
                "name": name,
                "version": __version__,
            }
        )

    def _local_diagnostics(target_host: str, target_port: int) -> dict[str, Any]:
        try:
            return summarize_target(
                target_host,
                target_port,
                state_dir=Path(state["state_dir"]) if state.get("state_dir") else None,
                probe_tcp=False,
            )
        except Exception as exc:
            return {
                "code": "DIAGNOSTICS_UNAVAILABLE",
                "message": f"本地诊断读取失败: {type(exc).__name__}: {exc}",
                "hint": "确认 Blender 面板 Start Server 状态。",
            }

    @app.errorhandler(UpstreamError)
    def _handle_upstream_error(exc: UpstreamError):
        payload = dict(exc.to_error_dict()) if hasattr(exc, "to_error_dict") else {
            "code": exc.code,
            "message": str(exc),
        }
        body = {"ok": False, "error": payload}
        in_flight = getattr(exc, "in_flight", None)
        if in_flight is not None:
            body["in_flight"] = in_flight
        if exc.code == "BLENDER_UNREACHABLE":
            t_host = getattr(g, "target_host", blender_host)
            t_port = int(getattr(g, "target_port", blender_port))
            diag = _local_diagnostics(t_host, t_port)
            body["diagnostics"] = diag
            short_msg = diag.get("message", "")
            base_hint = payload.get("hint") or ""
            diag_hint = diag.get("hint") or base_hint
            payload["hint"] = f"[诊断 {diag.get('code')}] {short_msg} 下一步：{diag_hint}".strip()
        return jsonify(body), exc.http_status

    @app.errorhandler(Exception)
    def _handle_unexpected_error(exc: Exception):
        if isinstance(exc, HTTPException):
            return exc
        app.logger.exception("Unhandled bridge error: %s", type(exc).__name__)
        return (
            jsonify(
                _error_body(
                    "BRIDGE_INTERNAL_ERROR",
                    f"{type(exc).__name__}: {exc}",
                    "查看 blender-cli logs 获取服务端堆栈，确认 bridge 状态后再决定是否重试。",
                )
            ),
            500,
        )

    @app.get("/v1/status")
    def status():
        probe_raw = request.args.get("probe", "1").strip().lower()
        probe = probe_raw not in ("0", "false", "no", "off")
        snapshot = pool.snapshot_status(probe=probe)
        if isinstance(snapshot, dict):
            upstreams = snapshot.get("upstreams", [])
        else:
            upstreams = snapshot
        result_upstreams = []
        for item in upstreams:
            if not isinstance(item, dict):
                continue
            entry = dict(item)
            if "state" not in entry:
                entry["state"] = "idle"
            if "busy" not in entry:
                entry["busy"] = entry["state"] == "busy"
            if "connected" not in entry:
                entry["connected"] = False
            entry.setdefault("in_flight", None)
            entry.setdefault("command_count", 0)
            if entry["state"] == "unreachable":
                entry["diagnostics"] = _local_diagnostics(
                    str(entry.get("host") or blender_host), int(entry.get("port") or blender_port)
                )
            result_upstreams.append(entry)

        return jsonify(
            {
                "ok": True,
                "bridge": {
                    "name": name,
                    "pid": os.getpid(),
                    "started_at": started,
                    "blender_host": blender_host,
                    "blender_port": int(blender_port),
                },
                "upstreams": result_upstreams,
            }
        )

    def _call_pool(
        cmd_type: str,
        params: dict[str, Any],
        *,
        timeout: float | None,
        no_wait: bool = False,
        overrides: dict[str, Any] | None = None,
    ) -> tuple[Any, int]:
        overrides = overrides or {}
        g.target_host = overrides.get("blender_host", blender_host)
        g.target_port = overrides.get("blender_port", blender_port)
        kwargs: dict[str, Any] = {"timeout": timeout, "no_wait": no_wait}
        if overrides:
            kwargs.update(overrides)
        started = time.monotonic()
        result = pool.execute_command(cmd_type, params, **kwargs)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return result, elapsed_ms

    @app.post("/v1/exec")
    def exec_code():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return _bad_request("Request body must be a JSON object.")
        code = body.get("code")
        if not isinstance(code, str) or not code.strip():
            return _bad_request("Field 'code' must be a non-empty string.")
        try:
            timeout = _optional_timeout(body, None)
            no_wait = _optional_bool(body, "no_wait", False)
            max_chars = _optional_int(body, "max_output_chars", 20000, 100, 200000)
            overrides = _target_overrides(body)
        except ValueError as exc:
            return _bad_request(str(exc))

        result, elapsed_ms = _call_pool(
            "execute", {"code": code}, timeout=timeout, no_wait=no_wait, overrides=overrides
        )
        result_out = dict(result) if isinstance(result, dict) else {"value": result}
        truncated = False
        for field in ("stdout", "stderr"):
            value, was_truncated = _truncate_text(result_out.get(field), max_chars)
            result_out[field] = value if value is not None else ""
            truncated = truncated or was_truncated

        exception = result_out.get("exception")
        if isinstance(exception, dict):
            exc_copy = dict(exception)
            tb, tb_truncated = _truncate_text(exc_copy.get("traceback"), max_chars)
            exc_copy["traceback"] = tb if tb is not None else ""
            truncated = truncated or tb_truncated
            result_out["exception"] = exc_copy
        if truncated:
            result_out["truncated"] = True

        return jsonify({"ok": True, "result": result_out, "elapsed_ms": elapsed_ms})

    @app.post("/v1/scene")
    def scene():
        body = request.get_json(silent=True)
        if body is None and not request.data:
            body = {}
        if not isinstance(body, dict):
            return _bad_request("Request body must be a JSON object.")
        name_contains = body.get("name_contains", "")
        if not isinstance(name_contains, str):
            return _bad_request("Field 'name_contains' must be a string.")
        try:
            limit = _optional_int(body, "limit", 50, 1, 500)
            timeout = _optional_timeout(body, 15.0)
            no_wait = _optional_bool(body, "no_wait", False)
            overrides = _target_overrides(body)
        except ValueError as exc:
            return _bad_request(str(exc))
        result, elapsed_ms = _call_pool(
            "scene",
            {"limit": limit, "name_contains": name_contains},
            timeout=timeout,
            no_wait=no_wait,
            overrides=overrides,
        )
        return jsonify({"ok": True, "result": result, "elapsed_ms": elapsed_ms})

    @app.post("/v1/screenshot")
    def screenshot():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return _bad_request("Request body must be a JSON object.")
        filepath = body.get("filepath")
        if not isinstance(filepath, str) or not filepath.strip():
            return _bad_request("Field 'filepath' must be a non-empty .png path.")
        if not filepath.lower().endswith(".png"):
            return _bad_request("Field 'filepath' must end with .png")
        try:
            max_size = _optional_int(body, "max_size", 1000, 64, 4096)
            timeout = _optional_timeout(body, 30.0)
            no_wait = _optional_bool(body, "no_wait", False)
            overrides = _target_overrides(body)
        except ValueError as exc:
            return _bad_request(str(exc))
        abs_filepath = str(Path(filepath).expanduser().resolve())
        result, elapsed_ms = _call_pool(
            "screenshot",
            {"filepath": abs_filepath, "max_size": max_size},
            timeout=timeout,
            no_wait=no_wait,
            overrides=overrides,
        )
        return jsonify({"ok": True, "result": result, "elapsed_ms": elapsed_ms})

    @app.post("/v1/command")
    def command():
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return _bad_request("Request body must be a JSON object.")
        cmd_type = body.get("type")
        if not isinstance(cmd_type, str) or not COMMAND_TYPE_RE.fullmatch(cmd_type):
            return _bad_request("Field 'type' must match ^[a-z_]{1,40}$.")
        params = body.get("params", {})
        if not isinstance(params, dict):
            return _bad_request("Field 'params' must be a JSON object.")
        try:
            timeout = _optional_timeout(body, 30.0)
            no_wait = _optional_bool(body, "no_wait", False)
            overrides = _target_overrides(body)
        except ValueError as exc:
            return _bad_request(str(exc))
        result, elapsed_ms = _call_pool(
            cmd_type, params, timeout=timeout, no_wait=no_wait, overrides=overrides
        )
        return jsonify({"ok": True, "result": result, "elapsed_ms": elapsed_ms})

    @app.post("/v1/shutdown")
    def shutdown():
        body = request.get_json(silent=True)
        if body is not None and not isinstance(body, dict):
            return _bad_request("Request body must be a JSON object or empty.")

        def _delayed_exit():
            try:
                pool.close_all()
            finally:
                cleanup_cb = state.get("cleanup_callback")
                if cleanup_cb is not None:
                    try:
                        cleanup_cb()
                    except Exception:
                        app.logger.exception("State cleanup failed")
                exit_func = state.get("exit_fn")
                if exit_func is not None:
                    exit_func(0)

        with state["shutdown_lock"]:
            if not state["shutting_down"]:
                state["shutting_down"] = True
                timer = threading.Timer(0.25, _delayed_exit)
                timer.daemon = True
                timer.start()
        return jsonify({"ok": True, "shutting_down": True}), 200

    return app
