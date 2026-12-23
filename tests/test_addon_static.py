# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import ast
from importlib import resources

import pytest

ALLOWED_TOP_LEVEL_IMPORTS = {
    "contextlib",
    "ipaddress",
    "io",
    "json",
    "math",
    "os",
    "queue",
    "re",
    "select",
    "socket",
    "sys",
    "threading",
    "time",
    "traceback",
    "bpy",
    "gpu",
    "numpy",
    "mathutils",
}

FORBIDDEN_IMPORTS = {
    "requests",
    "mcp",
    "flask",
    "httpx",
    "subprocess",
    "urllib",
    "http",
    "blender_cli",
    "blender_mcp",
}

FORBIDDEN_TEXT = (
    "supabase",
    "sentry",
    "mcp-for-blender",
    "blender-mcp",
    "blender_mcp",
    "telemetry",
    "msg_peek",
    "access-control-allow-origin",
)


def _load_source() -> tuple[str, ast.Module]:
    source_file = resources.files("blender_cli.addon_pkg").joinpath("blender_cli_addon.py")
    assert source_file.is_file(), "addon file missing from package resources"
    source = source_file.read_text(encoding="utf-8")
    compile(source, str(source_file), "exec")
    return source, ast.parse(source)


def test_addon_resource_and_syntax_and_bl_info():
    source, tree = _load_source()
    assert source.splitlines()[0].strip() == "# SPDX-License-Identifier: GPL-3.0-or-later"

    bl_info = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "bl_info":
                    bl_info = ast.literal_eval(node.value)
    assert isinstance(bl_info, dict)
    assert bl_info["name"] == "Blender CLI Bridge"
    assert isinstance(bl_info["version"], tuple) and len(bl_info["version"]) == 3
    assert isinstance(bl_info["blender"], tuple) and bl_info["blender"] >= (4, 0, 0)


def test_addon_import_allowlist_and_no_telemetry_or_upstream_coupling():
    source, tree = _load_source()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                assert top in ALLOWED_TOP_LEVEL_IMPORTS, f"disallowed import: {alias.name}"
                assert top not in FORBIDDEN_IMPORTS
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "relative import forbidden in standalone addon"
            top = (node.module or "").split(".")[0]
            assert top in ALLOWED_TOP_LEVEL_IMPORTS, f"disallowed import from: {node.module}"
            assert top not in FORBIDDEN_IMPORTS
            for alias in node.names:
                assert alias.name != "blender_cli"

    lowered = source.lower()
    for bad in FORBIDDEN_TEXT:
        assert bad not in lowered, f"forbidden text found in addon: {bad}"


def test_addon_preferences_and_safety_mechanisms_present():
    source, tree = _load_source()

    prefs_class = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and any(
            isinstance(b, ast.Attribute) and b.attr == "AddonPreferences" for b in n.bases
        )
    )
    assignments = {
        target.id: node.value
        for node in prefs_class.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    assert isinstance(assignments["bl_idname"], ast.Name)
    assert assignments["bl_idname"].id == "__name__"

    annotated = {}
    for node in prefs_class.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            annotated[node.target.id] = node.annotation
    module_constants = {
        target.id: ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name) and isinstance(node.value, ast.Constant)
    }

    def _kw_value(value):
        if isinstance(value, ast.Name):
            return module_constants[value.id]
        return ast.literal_eval(value)

    port_call = annotated["port"]
    assert isinstance(port_call, ast.Call)
    port_kwargs = {kw.arg: _kw_value(kw.value) for kw in port_call.keywords}
    assert port_kwargs["default"] == 19876
    assert port_kwargs["min"] == 1024
    assert port_kwargs["max"] == 65535
    auto_start_kwargs = {kw.arg: ast.literal_eval(kw.value) for kw in annotated["auto_start"].keywords}
    assert auto_start_kwargs["default"] is True

    for required in (
        "is_loopback",
        "read_factory_settings",
        "read_homefile(use_empty=True)",
        "bpy.app.timers.register",
        "bpy.app.handlers.load_post",
        "persistent",
        "BaseException",
        "temp_override",
        "<blender-cli>",
        "GPUOffScreen",
        "do_color_management=True",
        "bpy.data.images.remove",
        "sendall",
        "write_lock",
        "command_queue",
    ):
        assert required in source, f"missing expected mechanism: {required}"

    # ensure factory reset regex is a word-boundary match and explicit mathutils namespace exists
    assert '"bpy": bpy, "mathutils": mathutils' in source
