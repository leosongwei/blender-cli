# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import contextlib
import json
import queue
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass
class Reply:
    result: Any = None
    ok: bool = True
    error: dict[str, Any] | None = None
    delay: float = 0.0
    fragment_size: int | None = None
    close: bool = False
    raw: bytes | None = None
    id_override: Any = ...
    extra_bytes: bytes = b""


class DisconnectConnection(Exception):
    pass


def _close_quietly(sock: socket.socket) -> None:
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()


class FakeAddon:
    """Loopback TCP NDJSON fake of the Blender addon for offline tests."""

    def __init__(self, handler: Callable[[str, dict[str, Any]], Any] | None = None) -> None:
        self.handler = handler or self._default_handler
        self.received: list[dict[str, Any]] = []
        self._received_lock = threading.Lock()
        self._queue: queue.Queue[tuple[dict[str, Any], socket.socket]] = queue.Queue()
        self._running = True

        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(64)
        self._listener.settimeout(0.2)
        self.port = int(self._listener.getsockname()[1])
        self.addr = ("127.0.0.1", self.port)

        self._sockets: set[socket.socket] = set()
        self._write_locks: dict[socket.socket, threading.Lock] = {}
        self._conn_lock = threading.Lock()
        self._threads: list[threading.Thread] = []

        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._consumer_thread = threading.Thread(target=self._consume_loop, daemon=True)
        self._threads.extend([self._accept_thread, self._consumer_thread])
        self._accept_thread.start()
        self._consumer_thread.start()

    def _accept_loop(self) -> None:
        while self._running:
            try:
                sock, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with contextlib.suppress(OSError):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.settimeout(0.5)
            with self._conn_lock:
                if not self._running:
                    _close_quietly(sock)
                    break
                self._sockets.add(sock)
                self._write_locks[sock] = threading.Lock()
            t = threading.Thread(target=self._reader_loop, args=(sock,), daemon=True)
            self._threads.append(t)
            t.start()

    def _reader_loop(self, sock: socket.socket) -> None:
        buf = bytearray()
        try:
            while self._running:
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    idx = buf.find(b"\n")
                    if idx < 0:
                        break
                    raw_line = bytes(buf[:idx])
                    del buf[: idx + 1]
                    if not raw_line.strip():
                        continue
                    try:
                        req = json.loads(raw_line.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        self._send_payload(
                            sock,
                            (json.dumps({"id": None, "ok": False, "error": {"code": "INVALID_JSON"}}) + "\n").encode(),
                            None,
                        )
                        continue
                    with self._received_lock:
                        self.received.append(req)
                    self._queue.put((req, sock))
        finally:
            with self._conn_lock:
                self._sockets.discard(sock)
                self._write_locks.pop(sock, None)
            _close_quietly(sock)

    def _consume_loop(self) -> None:
        while self._running:
            try:
                req, sock = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                outcome = self.handler(req.get("type", ""), req.get("params") or {})
            except DisconnectConnection:
                self._close_tracked(sock)
                continue
            except Exception as exc:
                outcome = Reply(
                    ok=False,
                    error={"code": "FAKE_HANDLER_ERROR", "message": f"{type(exc).__name__}: {exc}"},
                )

            reply = outcome if isinstance(outcome, Reply) else Reply(result=outcome)
            if reply.close:
                self._close_tracked(sock)
                continue

            resp_id = req.get("id") if reply.id_override is ... else reply.id_override
            if reply.raw is not None:
                data = reply.raw
            elif reply.ok:
                data = (json.dumps({"id": resp_id, "ok": True, "result": reply.result}, ensure_ascii=False) + "\n").encode("utf-8")
            else:
                data = (
                    json.dumps(
                        {"id": resp_id, "ok": False, "error": reply.error or {"code": "FAKE_ERROR", "message": "error"}},
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")
            if reply.extra_bytes:
                data += reply.extra_bytes

            if reply.delay > 0:
                t = threading.Thread(
                    target=self._delayed_send,
                    args=(sock, data, reply.delay, reply.fragment_size),
                    daemon=True,
                )
                t.start()
            else:
                self._send_payload(sock, data, reply.fragment_size)

    def _delayed_send(self, sock: socket.socket, data: bytes, delay: float, fragment_size: int | None) -> None:
        time.sleep(delay)
        if not self._running:
            return
        self._send_payload(sock, data, fragment_size)

    def _send_payload(self, sock: socket.socket, data: bytes, fragment_size: int | None) -> None:
        with self._conn_lock:
            lock = self._write_locks.get(sock)
        if lock is None:
            return
        try:
            with lock:
                if fragment_size and fragment_size > 0:
                    for start in range(0, len(data), fragment_size):
                        sock.sendall(data[start : start + fragment_size])
                        time.sleep(0.001)
                else:
                    sock.sendall(data)
        except (OSError, ValueError):
            pass

    def _close_tracked(self, sock: socket.socket) -> None:
        with self._conn_lock:
            self._sockets.discard(sock)
        _close_quietly(sock)

    def _default_handler(self, cmd_type: str, params: dict[str, Any]) -> Any:
        if cmd_type == "ping":
            return {"pong": True, "timestamp": time.time()}
        if cmd_type == "info":
            return {
                "addon_version": "0.1.0",
                "protocol_version": 1,
                "blender_version": "4.5.0",
                "scene_name": "Scene",
                "blend_filepath": "",
                "frame_current": 1,
            }
        if cmd_type == "scene":
            return {
                "name": "Scene",
                "frame": 1,
                "object_count": 1,
                "materials_count": 0,
                "collection_names": [],
                "objects": [
                    {
                        "name": "Cube",
                        "type": "MESH",
                        "location": [0.0, 0.0, 0.0],
                        "dimensions": [2.0, 2.0, 2.0],
                        "visible": True,
                        "materials": [],
                    }
                ],
                "returned": 1,
                "total_matching": 1,
            }
        if cmd_type == "execute":
            code = params.get("code", "")
            if "raise " in code:
                return {
                    "success": False,
                    "stdout": "before error\n",
                    "stderr": "",
                    "exception": {
                        "type": "RuntimeError",
                        "message": "boom",
                        "traceback": 'Traceback (most recent call last):\n  File "<blender-cli>", line 2\nRuntimeError: boom\n',
                    },
                }
            return {"success": True, "stdout": f"ran:{len(code)}\n", "stderr": "", "exception": None}
        if cmd_type == "screenshot":
            filepath = params.get("filepath", "")
            return {"filepath": filepath, "width": 800, "height": 600, "method": "offscreen", "scene": "Scene"}
        return {}

    def received_count(self, cmd_type: str | None = None) -> int:
        with self._received_lock:
            if cmd_type is None:
                return len(self.received)
            return sum(1 for item in self.received if item.get("type") == cmd_type)

    def close(self) -> None:
        if not self._running:
            return
        self._running = False
        _close_quietly(self._listener)
        with self._conn_lock:
            sockets = list(self._sockets)
            self._sockets.clear()
            self._write_locks.clear()
        for sock in sockets:
            _close_quietly(sock)
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        for t in (self._accept_thread, self._consumer_thread):
            t.join(timeout=1.0)

    def __enter__(self) -> FakeAddon:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()
