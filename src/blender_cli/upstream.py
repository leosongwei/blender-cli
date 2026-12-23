# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import contextlib
import json
import socket
import threading
import time
import uuid
from typing import Any

MAX_RESPONSE_LINE_BYTES = 64 * 1024 * 1024
# Keep probe round trips well below 0.5s so status returns quickly even when main thread is busy.
PROBE_BUDGET_SEC = 0.25

NON_RETRY_HINT = (
    "请求已发出或已执行，Blender 中的操作可能仍在进行或已完成一部分。"
    "请先用 blender-cli status 查看是否仍在 busy，并查询场景状态后再决定是否重试，"
    "切勿盲目重复执行建模代码。"
)

UNREACHABLE_HINT = (
    "确认 Blender GUI 已打开、Blender CLI Bridge 插件已启用且 server 在运行"
    "（3D 视口 N → Blender CLI → Start Server，确认端口与 --blender-port 一致）。"
)


class UpstreamError(Exception):
    http_status = 502
    code = "UPSTREAM_ERROR"

    def __init__(
        self,
        message: str,
        *,
        hint: str | None = None,
        in_flight: dict[str, Any] | None = None,
        upstream_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint
        self.in_flight = in_flight
        self.upstream_code = upstream_code

    def to_error_dict(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.hint:
            error["hint"] = self.hint
        if self.upstream_code is not None:
            error["upstream_code"] = self.upstream_code
        return error


class UpstreamBusyError(UpstreamError):
    http_status = 409
    code = "UPSTREAM_BUSY"

    def __init__(
        self,
        message: str = "Another command is currently using the Blender connection.",
        *,
        in_flight: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, in_flight=in_flight)
        self.hint = (
            "另一条命令正在占用同一个 Blender 上游连接。可先运行 blender-cli status 查看 in_flight；"
            "稍后重试，或确认不要并发修改同一场景。"
        )


class BlenderUnreachableError(UpstreamError):
    http_status = 502
    code = "BLENDER_UNREACHABLE"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message, hint=hint or UNREACHABLE_HINT)


class UpstreamBrokenError(UpstreamError):
    http_status = 502
    code = "UPSTREAM_BROKEN"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message, hint=hint or NON_RETRY_HINT)


class UpstreamProtocolError(UpstreamBrokenError):
    pass


class UpstreamTimeoutError(UpstreamError):
    http_status = 504
    code = "UPSTREAM_TIMEOUT"

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message, hint=hint or NON_RETRY_HINT)


class AddonCommandError(UpstreamError):
    http_status = 502
    code = "ADDON_ERROR"

    def __init__(self, code: str, message: str, hint: str | None = None) -> None:
        super().__init__(message, hint=hint, upstream_code=code)


def _in_flight_snapshot(in_flight: dict[str, Any] | None) -> dict[str, Any] | None:
    if not in_flight:
        return None
    snapshot = dict(in_flight)
    started_at = snapshot.get("started_at")
    if isinstance(started_at, (int, float)):
        snapshot["elapsed_sec"] = round(max(0.0, time.time() - started_at), 1)
    return snapshot


class UpstreamConnection:
    def __init__(self, addr: tuple[str, int]) -> None:
        self.addr = (str(addr[0]), int(addr[1]))
        self.sock: socket.socket | None = None
        self.lock = threading.Lock()
        self._recv_buf = bytearray()
        self.in_flight: dict[str, Any] | None = None
        self.command_count = 0
        self.last_error = ""
        self.last_elapsed_ms = 0
        self.info: dict[str, Any] = {}
        self.uncertain_busy: dict[str, Any] | None = None
        self.probing = False

    def _drop_connection(self) -> None:
        sock = self.sock
        self.sock = None
        self._recv_buf.clear()
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()

    def close(self) -> None:
        self._drop_connection()

    def _open_socket(self, deadline: float) -> socket.socket:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise UpstreamTimeoutError(
                f"Timed out before connecting to Blender at {self.addr[0]}:{self.addr[1]}."
            )
        connect_timeout = min(3.0, max(0.05, remaining))
        sock = None
        try:
            sock = socket.create_connection(self.addr, timeout=connect_timeout)
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(max(0.001, deadline - time.monotonic()))
        except OSError as exc:
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.close()
            raise BlenderUnreachableError(
                f"Cannot connect to Blender addon at {self.addr[0]}:{self.addr[1]}: {exc}"
            ) from exc
        self.sock = sock
        self._recv_buf.clear()
        self.last_error = ""
        return sock

    def _round_trip_locked(
        self,
        cmd_type: str,
        params: dict[str, Any],
        deadline: float,
        *,
        count: bool = True,
        track_uncertain: bool = True,
    ) -> Any:
        req_id = uuid.uuid4().hex[:12]
        in_flight_info = {"request_id": req_id, "type": cmd_type, "started_at": time.time()}
        if track_uncertain:
            self.in_flight = in_flight_info
        started = time.monotonic()
        send_attempted = False
        try:
            if self.sock is None:
                sock = self._open_socket(deadline)
            else:
                sock = self.sock

            request = {"id": req_id, "type": cmd_type, "params": params}
            payload = (json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8")

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise UpstreamTimeoutError(
                    f"Timed out after {time.monotonic() - started:.2f}s on command {cmd_type!r}."
                )
            sock.settimeout(remaining)
            send_attempted = True
            sock.sendall(payload)

            while True:
                newline_idx = self._recv_buf.find(b"\n")
                if newline_idx >= 0:
                    raw_line = bytes(self._recv_buf[:newline_idx])
                    del self._recv_buf[: newline_idx + 1]
                    if not raw_line.strip():
                        continue
                    try:
                        resp = json.loads(raw_line.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError) as exc:
                        raise UpstreamProtocolError(
                            f"Invalid JSON response line from Blender: {exc}"
                        ) from exc
                    if not isinstance(resp, dict) or resp.get("id") != req_id:
                        got_id = resp.get("id") if isinstance(resp, dict) else None
                        raise UpstreamProtocolError(
                            f"Response id mismatch (expected {req_id!r}, got {got_id!r}); "
                            "upstream stream is out of sync."
                        )
                    if count:
                        self.command_count += 1
                    if resp.get("ok") is False:
                        error = resp.get("error")
                        if not isinstance(error, dict):
                            error = {}
                        upstream_code = str(error.get("code") or "UNKNOWN_ADDON_ERROR")
                        message = str(error.get("message") or "Blender addon returned an error.")
                        raise AddonCommandError(
                            upstream_code,
                            message,
                            hint=error.get("hint") if isinstance(error.get("hint"), str) else None,
                        )
                    self.last_error = ""
                    if track_uncertain:
                        self.uncertain_busy = None
                    result = resp.get("result")
                    if cmd_type == "info" and isinstance(result, dict):
                        self.info.update(result)
                    return result

                if len(self._recv_buf) > MAX_RESPONSE_LINE_BYTES:
                    raise UpstreamProtocolError(
                        f"Response line exceeds {MAX_RESPONSE_LINE_BYTES} bytes."
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise UpstreamTimeoutError(
                        f"Timed out after {time.monotonic() - started:.2f}s waiting for Blender "
                        f"response to {cmd_type!r}."
                    )
                sock.settimeout(min(remaining, 5.0))
                try:
                    chunk = sock.recv(65536)
                except (socket.timeout, TimeoutError):
                    if deadline - time.monotonic() <= 0:
                        raise
                    continue
                if not chunk:
                    raise UpstreamBrokenError("Blender socket closed connection before response")
                self._recv_buf.extend(chunk)
        except (UpstreamTimeoutError, UpstreamBrokenError, socket.timeout, TimeoutError, OSError):
            if track_uncertain and send_attempted:
                unfinished = dict(in_flight_info)
                unfinished["reason"] = (
                    "response not received before timeout/disconnect; "
                    "Blender main thread may still be executing"
                )
                self.uncertain_busy = unfinished
            raise
        finally:
            if track_uncertain:
                self.in_flight = None
            self.last_elapsed_ms = int((time.monotonic() - started) * 1000)

    def send_command(
        self,
        cmd_type: str,
        params: dict[str, Any],
        timeout: float = 120.0,
        no_wait: bool = False,
    ) -> Any:
        timeout = float(timeout)
        if timeout <= 0:
            raise ValueError("timeout must be > 0")
        deadline = time.monotonic() + timeout

        if no_wait:
            acquired = self.lock.acquire(blocking=False)
        else:
            wait_timeout = max(0.0, deadline - time.monotonic())
            acquired = self.lock.acquire(timeout=wait_timeout)
        if not acquired:
            raise UpstreamBusyError(in_flight=_in_flight_snapshot(self.in_flight))

        try:
            return self._round_trip_locked(cmd_type, params, deadline)
        except UpstreamTimeoutError as exc:
            self.last_error = str(exc)
            self._drop_connection()
            raise
        except (socket.timeout, TimeoutError) as exc:
            self.last_error = f"Timed out on {cmd_type!r}: {exc}"
            self._drop_connection()
            raise UpstreamTimeoutError(
                f"Timed out communicating with Blender at {self.addr[0]}:{self.addr[1]} "
                f"during {cmd_type!r} ({timeout:g}s)."
            ) from exc
        except UpstreamProtocolError as exc:
            self.last_error = str(exc)
            self._drop_connection()
            raise
        except UpstreamBrokenError as exc:
            self.last_error = str(exc)
            self._drop_connection()
            raise
        except BlenderUnreachableError as exc:
            self.last_error = str(exc)
            self._drop_connection()
            raise
        except UpstreamError:
            raise
        except OSError as exc:
            self.last_error = str(exc)
            self._drop_connection()
            raise UpstreamBrokenError(
                f"Socket error communicating with Blender at {self.addr[0]}:{self.addr[1]}: {exc}"
            ) from exc
        finally:
            self.lock.release()

    def snapshot(self, probe: bool, timeout: float = 2.0) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "host": self.addr[0],
            "port": self.addr[1],
            "state": "idle",
            "connected": self.sock is not None,
            "busy": False,
            "in_flight": None,
            "command_count": self.command_count,
        }
        if self.info.get("blender_version") is not None:
            entry["blender_version"] = self.info.get("blender_version")
        if self.info.get("scene_name") is not None:
            entry["scene_name"] = self.info.get("scene_name")

        acquired = self.lock.acquire(blocking=False)
        if not acquired:
            entry["connected"] = self.sock is not None
            if self.in_flight is not None:
                entry["state"] = "busy"
                entry["busy"] = True
                entry["in_flight"] = _in_flight_snapshot(self.in_flight)
            elif self.probing:
                # Another status probe holds the lock briefly; do not mislabel it as user work.
                entry["state"] = "idle"
                entry["probing"] = True
            elif self.uncertain_busy is not None:
                entry["state"] = "busy"
                entry["busy"] = True
                entry["in_flight"] = _in_flight_snapshot(self.uncertain_busy)
            else:
                entry["state"] = "idle"
            return entry

        try:
            entry["connected"] = self.sock is not None
            entry["command_count"] = self.command_count
            if self.info.get("blender_version") is not None:
                entry["blender_version"] = self.info.get("blender_version")
            if self.info.get("scene_name") is not None:
                entry["scene_name"] = self.info.get("scene_name")

            if not probe:
                if self.uncertain_busy is not None:
                    entry["state"] = "busy"
                    entry["busy"] = True
                    entry["in_flight"] = _in_flight_snapshot(self.uncertain_busy)
                elif self.sock is not None:
                    entry["state"] = "ready"
                elif self.last_error:
                    entry["state"] = "unreachable"
                else:
                    entry["state"] = "idle"
                return entry

            probe_budget = min(PROBE_BUDGET_SEC, max(0.05, float(timeout)))
            deadline = time.monotonic() + probe_budget
            self.probing = True
            try:
                pong = self._round_trip_locked(
                    "ping", {}, deadline, count=False, track_uncertain=False
                )
                if not isinstance(pong, dict) or not pong.get("pong"):
                    raise UpstreamProtocolError(f"Unexpected ping response: {pong!r}")
                self._round_trip_locked(
                    "info", {}, deadline, count=False, track_uncertain=False
                )
            except (UpstreamError, OSError, socket.timeout, TimeoutError) as exc:
                self.last_error = str(exc)
                self._drop_connection()
                entry["probe"] = "error"
                entry["error"] = str(exc)
                if isinstance(exc, BlenderUnreachableError):
                    self.uncertain_busy = None
                    entry["state"] = "unreachable"
                    entry["connected"] = False
                elif isinstance(
                    exc,
                    (UpstreamTimeoutError, UpstreamBrokenError, socket.timeout, TimeoutError),
                ) and not isinstance(exc, UpstreamProtocolError):
                    # TCP connected but main thread did not finish responding: busy, not offline.
                    if self.uncertain_busy is None:
                        self.uncertain_busy = {
                            "request_id": None,
                            "type": "unknown",
                            "started_at": time.time(),
                            "reason": "Blender main thread did not answer status ping within the probe budget",
                        }
                    entry["state"] = "busy"
                    entry["busy"] = True
                    entry["connected"] = False
                    entry["in_flight"] = _in_flight_snapshot(self.uncertain_busy)
                    entry["probe"] = "timeout"
                else:
                    entry["state"] = "unreachable"
                    entry["connected"] = False
            else:
                self.uncertain_busy = None
                self.last_error = ""
                entry["state"] = "ready"
                entry["busy"] = False
                entry["in_flight"] = None
                entry["connected"] = self.sock is not None
                entry["probe"] = "ok"
                entry["command_count"] = self.command_count
                if self.info.get("blender_version") is not None:
                    entry["blender_version"] = self.info.get("blender_version")
                if self.info.get("scene_name") is not None:
                    entry["scene_name"] = self.info.get("scene_name")
            finally:
                self.probing = False
            return entry
        finally:
            self.lock.release()


class UpstreamPool:
    def __init__(
        self,
        default_blender: tuple[str, int] = ("127.0.0.1", 19876),
        default_timeout: float = 120.0,
        max_timeout: float = 600.0,
    ) -> None:
        self.default_blender = (str(default_blender[0]), int(default_blender[1]))
        self.default_timeout = float(default_timeout)
        self.max_timeout = float(max_timeout)
        self._conns: dict[tuple[str, int], UpstreamConnection] = {}
        self._pool_lock = threading.Lock()
        self.last_elapsed_ms = 0

    def _address(
        self, blender_host: str | None = None, blender_port: int | None = None
    ) -> tuple[str, int]:
        host = blender_host if blender_host is not None else self.default_blender[0]
        port = blender_port if blender_port is not None else self.default_blender[1]
        return (str(host), int(port))

    def _get_connection(self, addr: tuple[str, int]) -> UpstreamConnection:
        with self._pool_lock:
            conn = self._conns.get(addr)
            if conn is None:
                conn = UpstreamConnection(addr)
                self._conns[addr] = conn
            return conn

    def execute_command(
        self,
        cmd_type: str,
        params: dict[str, Any],
        timeout: float | None = None,
        no_wait: bool = False,
        blender_host: str | None = None,
        blender_port: int | None = None,
    ) -> dict[str, Any]:
        effective_timeout = self.default_timeout if timeout is None else float(timeout)
        if effective_timeout <= 0:
            raise ValueError("timeout must be > 0")
        if self.max_timeout > 0:
            effective_timeout = min(effective_timeout, self.max_timeout)
        addr = self._address(blender_host, blender_port)
        conn = self._get_connection(addr)
        started = time.monotonic()
        result = conn.send_command(cmd_type, params, effective_timeout, no_wait=no_wait)
        self.last_elapsed_ms = int((time.monotonic() - started) * 1000)
        return result

    def snapshot_status(
        self,
        probe: bool = False,
        timeout: float = 2.0,
        blender_host: str | None = None,
        blender_port: int | None = None,
    ) -> dict[str, Any]:
        with self._pool_lock:
            conns = dict(self._conns)

        requested = self._address(blender_host, blender_port)
        addresses = list(conns)
        for addr in (self.default_blender, requested):
            if addr not in addresses:
                addresses.append(addr)

        entries: list[dict[str, Any]] = []
        for addr in addresses:
            conn = conns.get(addr)
            if conn is None:
                if probe:
                    conn = self._get_connection(addr)
                else:
                    entries.append(
                        {
                            "host": addr[0],
                            "port": addr[1],
                            "state": "idle",
                            "connected": False,
                            "busy": False,
                            "in_flight": None,
                            "command_count": 0,
                            "probed": False,
                        }
                    )
                    continue
            entries.append(conn.snapshot(probe=probe, timeout=timeout))
        return {"upstreams": entries}

    def close_all(self) -> None:
        with self._pool_lock:
            conns = list(self._conns.values())
            self._conns.clear()
        for conn in conns:
            conn.close()
