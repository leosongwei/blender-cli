# SPDX-License-Identifier: GPL-3.0-or-later

import os

import pytest


@pytest.fixture(autouse=True)
def isolated_runtime_env(tmp_path, monkeypatch):
    runtime = tmp_path / "xdg-runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    monkeypatch.delenv("BLENDER_BRIDGE_NAME", raising=False)
    monkeypatch.delenv("BLENDER_BRIDGE_TOKEN", raising=False)
    monkeypatch.delenv("BLENDER_ADDONS_DIR", raising=False)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    yield runtime
    assert os.environ.get("XDG_RUNTIME_DIR") == str(runtime)
