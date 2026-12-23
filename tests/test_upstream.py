# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import socket
import threading
import time

import pytest

from blender_cli.upstream import (
    AddonCommandError,
    BlenderUnreachableError,
    UpstreamBusyError,
    UpstreamBrokenError,
    UpstreamConnection,
    UpstreamPool,
    UpstreamProtocolError,
    UpstreamTimeoutError,
)
from fake_addon import Reply


def test_request_response_id_and_fragmented_utf8():
    def handler(cmd_type, params):
        if cmd_type == "ping":
            return Reply(result={"pong": True, "timestamp": 1.0}, fragment_size=2)
        return Reply(
            result={"echo": params.get("text"), "cmd": cmd_type},
            fragment_size=2,
        )

    with FakeAddonContext(handler) as fake:
        pool = UpstreamPool(default_blender=fake.addr, default_timeout=3.0)
        try:
            result = pool.execute_command("execute", {"text": "你好\n世界"}, timeout=3.0)
            assert result == {"echo": "你好\n世界", "cmd": "execute"}
            assert pool.execute_command("ping", {}, timeout=3.0)["pong"] is True
        finally:
            pool.close_all()


class FakeAddonContext:
    def __init__(self, handler=None):
        from fake_addon import FakeAddon

        self.fake = FakeAddon(handler)

    def __enter__(self):
        return self.fake

    def __exit__(self, *_args):
        self.fake.close()


def test_large_request_over_1mb():
    def handler(cmd_type, params):
        code = params["code"]
        return {"success": True, "stdout": str(len(code)), "stderr": "", "exception": None}

    with FakeAddonContext(handler) as fake:
        conn = UpstreamConnection(fake.addr)
        big = ("# 注释行\nx = 1\n" * 120000)
        assert len(big.encode("utf-8")) > 1024 * 1024
        result = conn.send_command("execute", {"code": big}, timeout=10.0)
        assert result["stdout"] == str(len(big))
        conn.close()


def test_concurrent_sends_are_serialized_on_one_connection():
    active = 0
    max_active = 0
    guard = threading.Lock()

    def handler(cmd_type, params):
        nonlocal active, max_active
        with guard:
            active += 1
            max_active = max(max_active, active)
        # Handler returns immediately and delayed delivery runs asynchronously.
        with guard:
            active -= 1
        return Reply(result={"n": params["n"]}, delay=0.005)

    with FakeAddonContext(handler) as fake:
        pool = UpstreamPool(default_blender=fake.addr, default_timeout=5.0)
        outcomes: dict[int, dict] = {}
        errors: list[BaseException] = []

        def worker(i: int):
            try:
                outcomes[i] = pool.execute_command("execute", {"n": i}, timeout=5.0)
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5.0)

        assert not errors
        assert max_active == 1
        assert {i: outcomes[i]["n"] for i in range(10)} == {i: i for i in range(10)}
        assert fake.received_count("execute") == 10
        pool.close_all()


def test_timeout_drops_socket_never_replays_and_isolates_late_response():
    execute_tags: list[str] = []
    state_lock = threading.Lock()

    def handler(cmd_type, params):
        if cmd_type == "execute":
            with state_lock:
                execute_tags.append(params["tag"])
            if params["tag"] == "first":
                return Reply(result={"tag": "first"}, delay=0.6)
            return {"tag": params["tag"], "fresh": True}
        return {"pong": True, "timestamp": time.time()}

    with FakeAddonContext(handler) as fake:
        pool = UpstreamPool(default_blender=fake.addr, default_timeout=2.0)
        addr = fake.addr
        with pytest.raises(UpstreamTimeoutError) as exc_info:
            pool.execute_command("execute", {"tag": "first"}, timeout=0.15)
        assert exc_info.value.hint and "切勿盲目重复执行" in exc_info.value.hint

        # Timed-out socket must be discarded immediately.
        old_conn = pool._conns[addr]
        assert old_conn.sock is None

        # Old delayed response is sent only to the closed old socket after 0.6s.
        result = pool.execute_command("execute", {"tag": "second"}, timeout=1.0)
        assert result == {"tag": "second", "fresh": True}
        time.sleep(0.55)
        assert pool.execute_command("ping", {}, timeout=1.0)["pong"] is True
        assert execute_tags == ["first", "second"]
        pool.close_all()


def test_response_id_mismatch_raises_protocol_error_and_next_call_reconnects():
    state = {"mismatch_once": True}

    def handler(cmd_type, params):
        if state["mismatch_once"]:
            state["mismatch_once"] = False
            return Reply(result={"bad": True}, id_override="someone-else")
        return {"ok_value": 42}

    with FakeAddonContext(handler) as fake:
        conn = UpstreamConnection(fake.addr)
        with pytest.raises(UpstreamProtocolError):
            conn.send_command("execute", {"code": "x"}, timeout=2.0)
        assert conn.sock is None
        result = conn.send_command("execute", {"code": "y"}, timeout=2.0)
        assert result == {"ok_value": 42}
        conn.close()


def test_unreachable_and_broken_connection_recovery():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        unused_port = s.getsockname()[1]

    pool = UpstreamPool(default_blender=("127.0.0.1", unused_port), default_timeout=1.0)
    with pytest.raises(BlenderUnreachableError) as exc_info:
        pool.execute_command("ping", {}, timeout=0.5)
    assert exc_info.value.hint
    pool.close_all()

    calls = {"n": 0}

    def handler(cmd_type, params):
        calls["n"] += 1
        if calls["n"] == 1:
            return Reply(close=True)
        return {"value": "second-connection-ok"}

    with FakeAddonContext(handler) as fake:
        pool = UpstreamPool(default_blender=fake.addr, default_timeout=2.0)
        with pytest.raises(UpstreamBrokenError):
            pool.execute_command("execute", {"code": "drop_me"}, timeout=1.0)
        assert fake.received_count("execute") == 1
        result = pool.execute_command("execute", {"code": "next"}, timeout=1.0)
        assert result == {"value": "second-connection-ok"}
        assert fake.received_count("execute") == 2
        pool.close_all()


def test_addon_error_keeps_stream_usable_and_busy_no_wait():
    def handler(cmd_type, params):
        if params.get("fail"):
            return Reply(ok=False, error={"code": "BAD_THING", "message": "bad params detail"})
        if cmd_type == "execute":
            return Reply(result={"done": True}, delay=0.4)
        return {"pong": True, "timestamp": time.time()}

    with FakeAddonContext(handler) as fake:
        pool = UpstreamPool(default_blender=fake.addr, default_timeout=2.0)
        with pytest.raises(AddonCommandError) as exc_info:
            pool.execute_command("execute", {"fail": True}, timeout=1.0)
        assert exc_info.value.upstream_code == "BAD_THING"
        assert "bad params detail" in str(exc_info.value)

        # Same connection remains usable because the envelope was well-framed.
        assert pool.execute_command("ping", {}, timeout=1.0)["pong"] is True

        outcome = []
        t = threading.Thread(
            target=lambda: pool.execute_command("execute", {"slow": True}, timeout=1.0)
        )
        t.start()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            with pool._pool_lock:
                conns = list(pool._conns.values())
            if conns and conns[0].in_flight and conns[0].in_flight["type"] == "execute":
                break
            time.sleep(0.005)
        with pytest.raises(UpstreamBusyError) as busy_info:
            pool.execute_command("ping", {}, timeout=1.0, no_wait=True)
        assert busy_info.value.in_flight is not None
        assert busy_info.value.in_flight["type"] == "execute"
        t.join(timeout=2.0)
        assert not t.is_alive()
        pool.close_all()
