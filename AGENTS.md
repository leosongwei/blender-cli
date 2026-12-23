# AGENTS.md

详细规格在 `docs/blender_draft.md`（运行目录/生命周期以本文件和最新代码为准，报告问题见修复后的 `.blender_cli` 方案）。

## 开发 agent 自身行为红线（特指维护本仓库的你）

- **绝不越权、绝不申请项目目录外的路径访问/写入权限**，不碰用户的 `~/.config`（如 Blender 配置与插件目录）、`uv tool` 全局安装环境或宿主进程。
- 凡是需要装到用户环境、刷新插件或重启 Blender 的操作，**只把命令写给用户，由用户在终端自己执行**。你只在本项目目录内读写、跑测试、构建 `dist/`。

## 常用命令与结构

```bash
uv sync --group dev   # 同步 .venv 与 uv.lock
uv run pytest -q      # 离线测试（无需 Blender，禁外网）
uv build              # 构建 whl/sdist 到 dist/（保留 dist/）
```

源码在 `src/blender_cli/`（单文件插件在 `addon_pkg/`）。测试隔离 `BLENDER_CLI_STATE_DIR`、临时 `XDG_RUNTIME_DIR` 等路径（`tests/conftest.py` 已自动隔离）。

## 修改硬约束

- **依赖**：运行时依赖仅 `flask`、`httpx`。插件只用标准库与 `bpy`/`gpu`/`numpy`/`mathutils`，不 import 外层 `blender_cli`。新 `.py` 首行 `# SPDX-License-Identifier: GPL-3.0-or-later`（空 `__init__.py` 除外）。
- **项目内落盘**：bridge 的 state/token/日志/锁和插件的 `addon-<pid>.json` 状态文件默认全部放项目 `.blender_cli/`（向上查找已有 `.blender_cli`，否则用 cwd 下新建路径）；插件读 `install-addon` 写在插件旁的 `blender_cli_state_dir.txt` 指针（或 `BLENDER_CLI_STATE_DIR` 环境变量）找到该项目目录，且插件落盘必须 `try/except` 保底不抛异常。只读命令（`status`/`logs`/`down`）绝不 `mkdir`。
- **插件线程/重试**：网络线程不碰 `bpy`；timer 回调缓存同一 bound method；`_drain_timer` 与 `exec` 捕获 `BaseException`；仅绑 loopback、拦截 `read_factory_settings`。自启动失败每 2s 重试最多约 60s，尊重 `_user_stopped` 与 `auto_start=False`。插件另有 `server_status` 命令返回内存 `last_error` 供在线诊断。
- **幂等/超时/输出**：已发出的 `execute` 超时绝不重发，丢弃旧 socket 供 `status` 报 `busy`（<0.5s）。`up` 默认 Popen `start_new_session=True` 后台运行（`--tmux` 可选，token 绝不上命令行），`down` 先 HTTP 关停再用 `is_bridge_server_pid` 核对身份发 SIGTERM。截图临时 image 块全部清理。
- **HTTP/CLI**：`httpx.Client` 传 `trust_env=False`；token `0600` 原子状态文件，不上命令行/日志；server 单进程 threaded、关 debug/reloader；`main()` 顶层兜底异常转干净文本/`--json` 不吐 traceback。
- **文档**：`README.md` 只写参考项目/安装/用法（用户要求）。改根目录 `skills/blender/SKILL.md` 后必须 `cp` 同步到 `src/blender_cli/resources/skills/blender/SKILL.md`（测试断言一致）。

## wheel 与 GitHub Release 发布

`dist/` 长期保留最新 `.whl` 和 `.tar.gz` 供手工安装，**勿删 `dist/` 目录本身**（已入 `.gitignore`）。

发布前提：用户确认发布与 git 操作，`gh auth status` 已登录，`git status` 干净，远端无同名 tag/release。

1. 改 `pyproject.toml`、`src/blender_cli/__init__.py` 的 `__version__`、插件 `bl_info["version"]` 三处为同一版本，`uv sync --group dev` 更新 `uv.lock`。
2. 跑下面流程（保留 `dist/`，只清旧包文件；上传前装进临时 venv 验证命令与 wheel 内插件/SKILL 资源齐全）：

```bash
uv run pytest -q
rm -rf build src/*.egg-info
rm -f dist/*.whl dist/*.tar.gz
uv build
VER=$(uv run python -c "import blender_cli; print(blender_cli.__version__)")
TAG="v$VER"
git tag -a "$TAG" -m "Release $TAG"
git push origin HEAD "$TAG"
gh release create "$TAG" \
  "dist/blender_cli_bridge-${VER}-py3-none-any.whl" \
  "dist/blender_cli_bridge-${VER}.tar.gz" \
  --title "Blender CLI Bridge $TAG" --generate-notes
```

发布后保留 `dist/` 产物。给用户的手工刷新流程为：重装 whl → 在目标项目目录执行 `blender-cli install-addon` 和 `blender-cli install-skills` → 用户在 Blender 重启或重勾选插件。
