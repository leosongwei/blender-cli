# SPDX-License-Identifier: GPL-3.0-or-later

import contextlib
import ipaddress
import io
import json
import os
import queue
import re
import socket
import threading
import time
import traceback

import bpy
import mathutils
from bpy.app.handlers import persistent

bl_info = {
    "name": "Blender CLI Bridge",
    "author": "Blender CLI contributors",
    "version": (0, 1, 0),
    "blender": (4, 0, 0),
    "location": "View3D > Sidebar > Blender CLI",
    "description": "Local TCP bridge for executing Blender Python via blender-cli",
    "category": "Interface",
}

PROTOCOL_VERSION = 1
DEFAULT_PORT = 19876
DEFAULT_BIND_ADDRESS = "127.0.0.1"
MAX_REQUEST_LINE_BYTES = 16 * 1024 * 1024
TIMER_INTERVAL_SEC = 0.05
FACTORY_RESET_RE = re.compile(r"\bread_factory_settings\b")
BACKGROUND_MODE_MESSAGE = (
    "Blender CLI Bridge: background mode (blender -b) is not supported because timers "
    "do not run reliably without a GUI loop. Run Blender with a GUI (or xvfb-run -a blender)."
)

_server = None
_user_stopped = False


class _InvalidParams(ValueError):
    pass


class _ClientConn:
    __slots__ = ("sock", "write_lock")

    def __init__(self, sock):
        self.sock = sock
        self.write_lock = threading.Lock()


def _close_socket(sock):
    if sock is None:
        return
    with contextlib.suppress(OSError):
        sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        sock.close()


def _normalize_bind_address(value):
    host = (value or DEFAULT_BIND_ADDRESS).strip()
    if host.lower() == "localhost":
        host = "127.0.0.1"
    try:
        addr = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(f"Invalid bind address {value!r}: {exc}") from exc
    if not addr.is_loopback:
        raise ValueError(
            f"Refusing non-loopback bind address {host!r}: this unauthenticated local "
            "command socket must only listen on a loopback address (127.0.0.1)."
        )
    return host


def _get_preferences(context=None):
    ctx = context if context is not None else bpy.context
    try:
        addon = ctx.preferences.addons.get(__name__)
        return addon.preferences if addon is not None else None
    except Exception:
        return None


def _param_int(params, key, default, minimum, maximum):
    value = params.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise _InvalidParams(f"Parameter {key!r} must be an integer.")
    return max(minimum, min(maximum, value))


def _param_str(params, key, default=None, required=False):
    if key not in params:
        if required:
            raise _InvalidParams(f"Missing required string parameter {key!r}.")
        return default
    value = params[key]
    if not isinstance(value, str):
        raise _InvalidParams(f"Parameter {key!r} must be a string.")
    if required and not value:
        raise _InvalidParams(f"Parameter {key!r} must not be empty.")
    return value


@contextlib.contextmanager
def _view3d_context():
    override = {}
    with contextlib.suppress(Exception):
        window = bpy.context.window
        windows = bpy.context.window_manager.windows
        if window is None and windows and len(windows) > 0:
            window = windows[0]
        if window is not None:
            override["window"] = window
        screen = window.screen if window is not None else bpy.context.screen
        area = None
        if screen is not None:
            for candidate in screen.areas:
                if candidate.type == "VIEW_3D":
                    area = candidate
                    break
        if area is not None:
            override["area"] = area
            for candidate_region in area.regions:
                if candidate_region.type == "WINDOW":
                    override["region"] = candidate_region
                    break

    if override and hasattr(bpy.context, "temp_override"):
        with contextlib.ExitStack() as stack:
            with contextlib.suppress(Exception):
                stack.enter_context(bpy.context.temp_override(**override))
            yield
    else:
        yield


def _error_response(request_id, code, message, tb=None):
    error = {"code": code, "message": message}
    if tb is not None:
        error["traceback"] = tb
    return {"id": request_id, "ok": False, "error": error}


def _serialize_envelope(envelope):
    try:
        return (json.dumps(envelope, ensure_ascii=False) + "\n").encode("utf-8")
    except (TypeError, ValueError):
        fallback = {
            "id": envelope.get("id") if isinstance(envelope, dict) else None,
            "ok": True,
            "result": repr(envelope.get("result")) if isinstance(envelope, dict) else repr(envelope),
        }
        try:
            return (json.dumps(fallback, ensure_ascii=False) + "\n").encode("utf-8")
        except BaseException:
            fallback_bytes = (
                '{"id": null, "ok": false, "error": '
                '{"code": "SERIALIZATION_ERROR", "message": "Result is not JSON serializable."}}\n'
            )
            return fallback_bytes.encode("utf-8")


class _BridgeServer:
    def __init__(self):
        self.running = False
        self.socket = None
        self.bind_address = DEFAULT_BIND_ADDRESS
        self.port = DEFAULT_PORT
        self.last_error = ""
        self.command_queue = queue.Queue()
        self._clients = set()
        self._dead_clients = set()
        self._clients_lock = threading.Lock()
        self._accept_thread = None
        # Blender compares timer callbacks by object identity, so cache the bound method once.
        self._timer_callback = self._drain_timer

    def _desired_addr_label(self):
        listener = self.socket
        if listener is not None:
            with contextlib.suppress(OSError):
                host, port = listener.getsockname()[:2]
                return f"{host}:{port}"
        return f"{self.bind_address}:{self.port}"

    def is_running(self):
        thread_alive = self._accept_thread is not None and self._accept_thread.is_alive()
        try:
            timer_registered = bpy.app.timers.is_registered(self._timer_callback)
        except Exception:
            timer_registered = False
        return bool(self.running and self.socket is not None and thread_alive and timer_registered)

    def start(self, port=DEFAULT_PORT, bind_address=DEFAULT_BIND_ADDRESS):
        if bpy.app.background:
            self.last_error = BACKGROUND_MODE_MESSAGE
            print(BACKGROUND_MODE_MESSAGE)
            return False
        if self.is_running():
            return True
        if self.running or self.socket is not None:
            self.stop()

        try:
            host = _normalize_bind_address(bind_address)
        except ValueError as exc:
            self.last_error = f"Blender CLI Bridge: {exc}"
            print(self.last_error)
            return False

        listener = None
        try:
            family = socket.AF_INET6 if ":" in host else socket.AF_INET
            listener = socket.socket(family, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind((host, int(port)))
            listener.listen(16)
            listener.settimeout(1.0)
        except Exception as exc:
            _close_socket(listener)
            self.socket = None
            self.running = False
            self.last_error = f"Blender CLI Bridge: failed to listen on {host}:{port}: {exc}"
            print(self.last_error)
            return False

        self._drain_queue()
        with self._clients_lock:
            stale = list(self._clients)
            self._clients.clear()
            self._dead_clients.clear()
        for conn in stale:
            _close_socket(conn.sock)

        self.bind_address = host
        self.port = int(port)
        self.socket = listener
        self.running = True
        self.last_error = ""
        try:
            if not bpy.app.timers.is_registered(self._timer_callback):
                bpy.app.timers.register(
                    self._timer_callback, first_interval=TIMER_INTERVAL_SEC, persistent=True
                )
            accept_thread = threading.Thread(
                target=self._accept_loop,
                args=(listener,),
                name="blender-cli-accept",
                daemon=True,
            )
            self._accept_thread = accept_thread
            accept_thread.start()
        except Exception as exc:
            self.stop()
            self.last_error = f"Blender CLI Bridge: failed to start server: {exc}"
            print(self.last_error)
            return False

        print(f"Blender CLI Bridge: listening on {host}:{self.port}")
        return True

    def stop(self):
        self.running = False
        with contextlib.suppress(Exception):
            if bpy.app.timers.is_registered(self._timer_callback):
                bpy.app.timers.unregister(self._timer_callback)

        listener = self.socket
        self.socket = None
        _close_socket(listener)

        accept_thread = self._accept_thread
        self._accept_thread = None
        if accept_thread is not None and accept_thread is not threading.current_thread():
            accept_thread.join(timeout=1.0)

        with self._clients_lock:
            clients = list(self._clients)
            self._clients.clear()
            self._dead_clients.clear()
        for conn in clients:
            _close_socket(conn.sock)
        self._drain_queue()

    def _drain_queue(self):
        while True:
            try:
                self.command_queue.get_nowait()
            except queue.Empty:
                break

    def _mark_dead(self, conn, close=True):
        with self._clients_lock:
            self._clients.discard(conn)
            self._dead_clients.add(conn)
        if close:
            _close_socket(conn.sock)

    def _send_bytes(self, conn, data):
        try:
            with conn.write_lock:
                conn.sock.sendall(data)
            return True
        except (OSError, ValueError):
            self._mark_dead(conn)
            return False

    def _send_object(self, conn, obj):
        return self._send_bytes(conn, _serialize_envelope(obj))

    def _accept_loop(self, listener):
        while self.running and self.socket is listener:
            try:
                sock, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                if not self.running or self.socket is not listener:
                    break
                time.sleep(0.05)
                continue
            except Exception as exc:
                if not self.running or self.socket is not listener:
                    break
                self.last_error = f"Accept error: {exc}"
                time.sleep(0.1)
                continue

            with self._clients_lock:
                if not self.running or self.socket is not listener:
                    _close_socket(sock)
                    break
                conn = _ClientConn(sock)
                self._clients.add(conn)
            thread = threading.Thread(
                target=self._client_reader,
                args=(conn,),
                name="blender-cli-client",
                daemon=True,
            )
            try:
                thread.start()
            except Exception:
                self._mark_dead(conn)

    def _client_reader(self, conn):
        reader = None
        try:
            reader = conn.sock.makefile("rb")
            while self.running:
                line = reader.readline(MAX_REQUEST_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_REQUEST_LINE_BYTES and not line.endswith(b"\n"):
                    self._send_object(
                        conn,
                        _error_response(
                            None,
                            "REQUEST_TOO_LARGE",
                            f"Request line exceeds {MAX_REQUEST_LINE_BYTES} bytes.",
                        ),
                    )
                    break
                if not line.strip():
                    continue
                try:
                    req = json.loads(line.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    self._send_object(
                        conn,
                        _error_response(None, "INVALID_JSON", "Request line is not valid UTF-8 JSON."),
                    )
                    continue
                if not isinstance(req, dict):
                    self._send_object(
                        conn,
                        _error_response(None, "INVALID_REQUEST", "Request must be a JSON object."),
                    )
                    continue

                req_id = req.get("id")
                valid_id = isinstance(req_id, (str, int)) and not isinstance(req_id, bool)
                cmd_type = req.get("type")
                params = req.get("params", {})
                if (
                    not valid_id
                    or (isinstance(req_id, str) and not req_id)
                    or not isinstance(cmd_type, str)
                    or not cmd_type
                    or not isinstance(params, dict)
                ):
                    error_id = req_id if valid_id else None
                    self._send_object(
                        conn,
                        _error_response(
                            error_id,
                            "INVALID_REQUEST",
                            "Request requires non-empty string 'type', str/int 'id', and dict 'params'.",
                        ),
                    )
                    continue
                self.command_queue.put((req, conn))
        except (OSError, ValueError):
            pass
        except Exception:
            self.last_error = f"Client reader error: {traceback.format_exc(limit=1).strip()}"
        finally:
            if reader is not None:
                with contextlib.suppress(Exception):
                    reader.close()
            self._mark_dead(conn, close=True)

    def _drain_timer(self):
        try:
            if not self.running:
                return None
            while self.running:
                try:
                    req, conn = self.command_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    with self._clients_lock:
                        is_dead = conn in self._dead_clients or conn not in self._clients
                    if is_dead:
                        continue
                    try:
                        envelope = self.execute_command(req)
                    except BaseException as exc:
                        envelope = _error_response(
                            req.get("id"), "INTERNAL_ERROR", str(exc), traceback.format_exc()
                        )
                    data = _serialize_envelope(envelope)
                    self._send_bytes(conn, data)
                except BaseException:
                    self._mark_dead(conn)
            return TIMER_INTERVAL_SEC if self.running else None
        except BaseException:
            print("Blender CLI Bridge: drain timer error (kept alive):\n" + traceback.format_exc())
            return TIMER_INTERVAL_SEC if self.running else None

    def execute_command(self, req):
        request_id = req.get("id") if isinstance(req, dict) else None
        cmd_type = req.get("type") if isinstance(req, dict) else None
        params = req.get("params", {}) if isinstance(req, dict) else {}
        if not isinstance(params, dict):
            return _error_response(request_id, "INVALID_PARAMS", "params must be a JSON object.")

        handlers = {
            "ping": self._cmd_ping,
            "info": self._cmd_info,
            "scene": self._cmd_scene,
            "execute": self._cmd_execute,
            "screenshot": self._cmd_screenshot,
        }
        handler = handlers.get(cmd_type)
        if handler is None:
            return _error_response(request_id, "UNKNOWN_COMMAND", f"Unknown command type: {cmd_type!r}")
        try:
            result = handler(params)
            return {"id": request_id, "ok": True, "result": result}
        except _InvalidParams as exc:
            return _error_response(request_id, "INVALID_PARAMS", str(exc))
        except BaseException as exc:
            code = "SCREENSHOT_FAILED" if cmd_type == "screenshot" else "INTERNAL_ERROR"
            return _error_response(request_id, code, str(exc), traceback.format_exc())

    def _cmd_ping(self, params):
        return {"pong": True, "timestamp": time.time()}

    def _cmd_info(self, params):
        scene = bpy.context.scene
        return {
            "addon_version": ".".join(str(part) for part in bl_info["version"]),
            "protocol_version": PROTOCOL_VERSION,
            "blender_version": str(bpy.app.version_string),
            "scene_name": scene.name if scene is not None else "",
            "blend_filepath": str(bpy.data.filepath or ""),
            "frame_current": int(scene.frame_current) if scene is not None else 0,
        }

    def _cmd_scene(self, params):
        limit = _param_int(params, "limit", 50, 1, 500)
        name_contains = _param_str(params, "name_contains", "", required=False) or ""
        scene = bpy.context.scene
        needle = name_contains.lower()
        matching = []
        for obj in scene.objects:
            name = str(obj.name)
            if needle and needle not in name.lower():
                continue
            try:
                visible = bool(obj.visible_get())
            except Exception:
                visible = not bool(getattr(obj, "hide_render", False))
            materials = []
            for slot in obj.material_slots:
                mat = slot.material
                if mat is not None:
                    materials.append(str(mat.name))
                    if len(materials) >= 8:
                        break
            matching.append(
                {
                    "name": name,
                    "type": str(obj.type),
                    "location": [round(float(x), 4) for x in obj.location],
                    "dimensions": [round(float(x), 4) for x in obj.dimensions],
                    "visible": visible,
                    "materials": materials,
                }
            )

        top_collections = [str(coll.name) for coll in list(scene.collection.children)[:100]]
        return {
            "name": str(scene.name),
            "frame": int(scene.frame_current),
            "object_count": len(scene.objects),
            "materials_count": len(bpy.data.materials),
            "collection_names": top_collections,
            "objects": matching[:limit],
            "returned": min(limit, len(matching)),
            "total_matching": len(matching),
        }

    def _cmd_execute(self, params):
        code = _param_str(params, "code", required=True)
        if not code.strip():
            raise _InvalidParams("Parameter 'code' must not be empty.")
        if FACTORY_RESET_RE.search(code):
            message = (
                "Refusing code containing read_factory_settings because it resets preferences "
                "and disables this bridge. 如需清空场景重新开始，请使用 "
                "`bpy.ops.wm.read_homefile(use_empty=True)`（会丢弃未保存改动，执行前确认已保存或用户同意）。"
            )
            return {
                "success": False,
                "stdout": "",
                "stderr": "",
                "exception": {
                    "type": "ForbiddenOperationError",
                    "message": message,
                    "traceback": "",
                },
            }

        out_buf = io.StringIO()
        err_buf = io.StringIO()
        namespace = {"__name__": "__blender_cli__", "bpy": bpy, "mathutils": mathutils}
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            try:
                with _view3d_context():
                    code_obj = compile(code, "<blender-cli>", "exec")
                    exec(code_obj, namespace)
            except BaseException as exc:
                exception_type = type(exc).__name__
                message = str(exc)
                if isinstance(exc, SystemExit):
                    message = (
                        f"Script called sys.exit({exc.code}); execution stopped, "
                        "Blender is still running."
                    )
                return {
                    "success": False,
                    "stdout": out_buf.getvalue(),
                    "stderr": err_buf.getvalue(),
                    "exception": {
                        "type": exception_type,
                        "message": message,
                        "traceback": traceback.format_exc(),
                    },
                }

        return {
            "success": True,
            "stdout": out_buf.getvalue(),
            "stderr": err_buf.getvalue(),
            "exception": None,
        }

    def _find_view3d(self):
        candidates = []
        current_window = bpy.context.window
        current_screen = bpy.context.screen
        if current_screen is not None:
            candidates.append(current_screen)
        window_manager = bpy.context.window_manager
        windows = list(window_manager.windows) if window_manager is not None else []
        if current_window is None and windows:
            current_window = windows[0]
        for window in windows:
            if window.screen is not None and all(window.screen != s for s in candidates):
                candidates.append(window.screen)

        for screen in candidates:
            for area in screen.areas:
                if area.type != "VIEW_3D":
                    continue
                space = area.spaces.active
                region = next((r for r in area.regions if r.type == "WINDOW"), None)
                r3d = getattr(space, "region_3d", None)
                if space is not None and region is not None and r3d is not None:
                    owner_window = next(
                        (w for w in windows if w.screen == screen),
                        current_window,
                    )
                    return owner_window, area, space, region, r3d
        raise RuntimeError(
            "No VIEW_3D viewport with an active WINDOW region and RegionView3D was found in any Blender window."
        )

    def _cmd_screenshot(self, params):
        raw_filepath = _param_str(params, "filepath", required=True)
        if not raw_filepath.lower().endswith(".png"):
            raise _InvalidParams("Parameter 'filepath' must end with .png")
        max_size = _param_int(params, "max_size", 1000, 64, 4096)
        filepath = os.path.abspath(os.path.expanduser(raw_filepath))
        parent = os.path.dirname(filepath)
        if parent:
            os.makedirs(parent, exist_ok=True)

        window, area, space, region, r3d = self._find_view3d()
        src_w, src_h = max(1, int(region.width)), max(1, int(region.height))
        scale = min(1.0, max_size / max(src_w, src_h))
        width = max(1, int(src_w * scale))
        height = max(1, int(src_h * scale))

        offscreen_error = None
        try:
            import gpu
            import numpy as np

            offscreen = gpu.types.GPUOffScreen(width, height)
            try:
                offscreen.draw_view3d(
                    bpy.context.scene,
                    bpy.context.view_layer,
                    space,
                    region,
                    r3d.view_matrix,
                    r3d.window_matrix,
                    do_color_management=True,
                )
                buf = offscreen.texture_color.read()
            finally:
                offscreen.free()

            buf.dimensions = width * height * 4
            pixels = np.asarray(buf, dtype=np.float32) / 255.0
            if pixels.size != width * height * 4:
                raise RuntimeError(
                    f"Unexpected GPU pixel buffer size {pixels.size}, expected {width * height * 4}."
                )
            image = bpy.data.images.new("blender_cli_tmp_shot", width, height, alpha=True)
            try:
                image.pixels.foreach_set(pixels.ravel())
                image.filepath_raw = filepath
                image.file_format = "PNG"
                image.save()
            finally:
                with contextlib.suppress(Exception):
                    bpy.data.images.remove(image)
            method = "offscreen"
        except Exception as exc:
            offscreen_error = exc
            method = "window_grab"
            try:
                override = {}
                if window is not None:
                    override["window"] = window
                override["area"] = area
                override["region"] = region
                if hasattr(bpy.context, "temp_override"):
                    with bpy.context.temp_override(**override):
                        result = bpy.ops.screen.screenshot_area(filepath=filepath)
                else:
                    result = bpy.ops.screen.screenshot_area(filepath=filepath)
                if "FINISHED" not in result:
                    raise RuntimeError(f"screenshot_area returned {result!r}")

                loaded = bpy.data.images.load(filepath, check_existing=False)
                try:
                    cur_w, cur_h = int(loaded.size[0]), int(loaded.size[1])
                    if (cur_w, cur_h) != (width, height):
                        loaded.scale(width, height)
                    loaded.filepath_raw = filepath
                    loaded.file_format = "PNG"
                    loaded.save()
                finally:
                    with contextlib.suppress(Exception):
                        bpy.data.images.remove(loaded)
            except Exception as fallback_exc:
                raise RuntimeError(
                    f"Offscreen screenshot failed ({offscreen_error}); "
                    f"window_grab fallback also failed ({fallback_exc})."
                ) from fallback_exc

        return {
            "filepath": os.path.abspath(filepath),
            "width": int(width),
            "height": int(height),
            "method": method,
            "scene": str(bpy.context.scene.name) if bpy.context.scene is not None else "",
        }


def _get_server():
    global _server
    if _server is None:
        _server = _BridgeServer()
    return _server


def _start_from_preferences():
    global _user_stopped
    _user_stopped = False
    prefs = _get_preferences()
    port = int(getattr(prefs, "port", DEFAULT_PORT)) if prefs is not None else DEFAULT_PORT
    bind_address = (
        str(getattr(prefs, "bind_address", DEFAULT_BIND_ADDRESS))
        if prefs is not None
        else DEFAULT_BIND_ADDRESS
    )
    return _get_server().start(port=port, bind_address=bind_address)


@persistent
def _on_load_post(*_args):
    _schedule_start_check()


def _ensure_started_once():
    try:
        if bpy.app.background:
            return None
        prefs = _get_preferences()
        auto_start = bool(getattr(prefs, "auto_start", True)) if prefs is not None else True
        if not auto_start or _user_stopped:
            return None
        port = int(getattr(prefs, "port", DEFAULT_PORT)) if prefs is not None else DEFAULT_PORT
        bind_address = (
            str(getattr(prefs, "bind_address", DEFAULT_BIND_ADDRESS))
            if prefs is not None
            else DEFAULT_BIND_ADDRESS
        )
        try:
            normalized_bind = _normalize_bind_address(bind_address)
        except ValueError:
            normalized_bind = bind_address

        server = _get_server()
        if server.is_running():
            if server.port != port or server.bind_address != normalized_bind:
                server.stop()
                server.start(port=port, bind_address=normalized_bind)
            return None
        server.start(port=port, bind_address=normalized_bind)
    except Exception:
        print("Blender CLI Bridge: auto-start check failed:\n" + traceback.format_exc())
    return None


def _schedule_start_check():
    with contextlib.suppress(Exception):
        if not bpy.app.timers.is_registered(_ensure_started_once):
            bpy.app.timers.register(_ensure_started_once, first_interval=0.5, persistent=True)


class BLENDERCLI_AddonPreferences(bpy.types.AddonPreferences):
    bl_idname = __name__

    port: bpy.props.IntProperty(name="Port", default=DEFAULT_PORT, min=1024, max=65535)
    auto_start: bpy.props.BoolProperty(name="Auto-start on Blender load", default=True)
    bind_address: bpy.props.StringProperty(name="Bind Address", default=DEFAULT_BIND_ADDRESS)

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "port")
        layout.prop(self, "auto_start")
        layout.prop(self, "bind_address")
        layout.label(text="Bind address must be loopback (for example 127.0.0.1).")


class BLENDERCLI_OT_start_server(bpy.types.Operator):
    bl_idname = "blender_cli.start_server"
    bl_label = "Start Server"
    bl_description = "Start the local Blender CLI Bridge TCP server"

    def execute(self, context):
        ok = _start_from_preferences()
        if not ok:
            server = _get_server()
            self.report({"WARNING"}, server.last_error or "Blender CLI Bridge failed to start.")
        return {"FINISHED"}


class BLENDERCLI_OT_stop_server(bpy.types.Operator):
    bl_idname = "blender_cli.stop_server"
    bl_label = "Stop Server"
    bl_description = "Stop the local Blender CLI Bridge TCP server"

    def execute(self, context):
        global _user_stopped
        _user_stopped = True
        _get_server().stop()
        return {"FINISHED"}


class BLENDERCLI_PT_panel(bpy.types.Panel):
    bl_label = "Blender CLI"
    bl_idname = "BLENDERCLI_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Blender CLI"

    def draw(self, context):
        layout = self.layout
        prefs = _get_preferences(context)
        port = int(getattr(prefs, "port", DEFAULT_PORT)) if prefs is not None else DEFAULT_PORT
        server = _server
        running = False
        if server is not None:
            with contextlib.suppress(Exception):
                running = server.is_running()

        if running:
            layout.label(text=f"Status: running ({server._desired_addr_label()})", icon="CHECKMARK")
        else:
            layout.label(text="Status: stopped", icon="X")

        row = layout.row(align=True)
        row.operator("blender_cli.start_server", text="Start Server")
        row.operator("blender_cli.stop_server", text="Stop Server")

        if server is not None and server.last_error:
            box = layout.box()
            for line in server.last_error.splitlines()[:4]:
                box.label(text=line[:100])

        layout.label(text="Control Blender with the blender-cli command-line tool.")
        layout.label(text=f"Preferred port: {port}")


_CLASSES = (
    BLENDERCLI_AddonPreferences,
    BLENDERCLI_OT_start_server,
    BLENDERCLI_OT_stop_server,
    BLENDERCLI_PT_panel,
)


def register():
    global _user_stopped
    _user_stopped = False
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    if _on_load_post not in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.append(_on_load_post)
    _schedule_start_check()


def unregister():
    global _user_stopped
    _user_stopped = True
    with contextlib.suppress(Exception):
        if bpy.app.timers.is_registered(_ensure_started_once):
            bpy.app.timers.unregister(_ensure_started_once)
    if _on_load_post in bpy.app.handlers.load_post:
        bpy.app.handlers.load_post.remove(_on_load_post)
    if _server is not None:
        _server.stop()
    for cls in reversed(_CLASSES):
        with contextlib.suppress(Exception):
            bpy.utils.unregister_class(cls)


if __name__ == "__main__":
    register()
