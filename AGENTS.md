# AGENTS.md

详细规格在 `docs/blender_draft.md`。本仓库用 `uv` 管理（`src/` 布局，GPL-3.0-or-later），驱动本机 GUI Blender（不支持 `-b`）。独立实现：禁止 import/复制/依赖 `ref/` 代码或包，禁用 `mcp`/FastMCP。`ref/` 只读，根 `.gitignore` 已忽略 `ref/`、`tmux*`、`dist/`、`.blender_shots/` 等。未经用户明确要求并确认，不做 git commit、tag、push 或发布。

## 常用命令

```bash
uv sync --group dev   # 同步 .venv 与 uv.lock
uv run pytest -q      # 离线测试（无需 Blender，禁外网）
uv build              # 构建 whl/sdist 到 dist/
```

源码在 `src/blender_cli/`（单文件插件在 `addon_pkg/`），agent 建模手册在 `skills/blender/SKILL.md`。测试须隔离 `XDG_RUNTIME_DIR`、`--addons-dir` 到临时目录，tmux 用专用 `--name` 并清理。

## 硬约束

- **依赖**：运行时依赖仅 `flask`、`httpx`。插件只用标准库与 `bpy`/`gpu`/`numpy`/`mathutils`，不 import 外层 `blender_cli` 或第三方包。新 `.py` 首行 `# SPDX-License-Identifier: GPL-3.0-or-later`（空 `__init__.py` 除外）。
- **插件**：网络线程不碰 `bpy`（只在主线程 timer 执行）；不用 `MSG_PEEK`；timer 回调缓存同一 bound method；`_drain_timer` 与 `exec` 捕获 `BaseException`；仅 loopback；拦截 `read_factory_settings`；断开跳过未执行队列项。
- **幂等/超时/输出**：已发出的 `execute` 超时绝不重发，丢弃旧 socket 并记未完结任务供 `status` 报 `busy`；`status` 不抢锁（忙时 <0.5s）。文本 `exec` stdout 只给脚本 stdout（含异常前输出）、`shot` stdout 只给路径；截图默认写 `.blender_shots/`，临时 image 块用 `check_existing=False` 清理且不残留。
- **HTTP/CLI**：`httpx.Client` 传 `trust_env=False`；token 存 `0600` 原子状态文件（目录 `0700`），不上命令行/日志、核对 pid 清理；server 单进程 threaded、关 debug/reloader；`up` 用 `sys.executable -m blender_cli.server` 加锁跑 tmux。
- **文档/Skill 同步**：`README.md` 只写参考项目/安装/用法，勿写实现细节（用户要求）。改根目录 `skills/blender/SKILL.md` 后必须同步覆盖 `src/blender_cli/resources/skills/blender/SKILL.md`（测试断言一致，`install-skills` 读包内副本）。

## wheel 与 GitHub Release 发布

`dist/` 在开发目录**长期保留**最新 `.whl` 和 `.tar.gz` 供手工安装，**勿删 `dist/` 目录本身**（内部自动生成的 `.gitignore` 正常）。产物靠 Release 上传，不进 git。

发布前提：用户确认发布与 git 操作，`gh auth status` 已登录，`git status` 干净，远端无同名 tag/release。

1. **对齐版本**：改 `pyproject.toml`、`src/blender_cli/__init__.py` 的 `__version__`、插件 `bl_info["version"]` 三处为同一版本，跑 `uv sync --group dev` 更新 `uv.lock`。
2. **构建校验发布**：执行下面流程；上传前装进临时 venv 验证各子命令可用：

```bash
uv run pytest -q
rm -rf build src/*.egg-info
rm -f dist/*.whl dist/*.tar.gz   # 只清 dist 里的旧文件，保留 dist/
uv build
# 校验 wheel 含 blender_cli_addon.py、resources/skills/blender/SKILL.md、LICENSE 后（需确认 git push）：
VER=$(uv run python -c "import blender_cli; print(blender_cli.__version__)")
TAG="v$VER"
git tag -a "$TAG" -m "Release $TAG"
git push origin HEAD "$TAG"
gh release create "$TAG" \
  "dist/blender_cli_bridge-${VER}-py3-none-any.whl" \
  "dist/blender_cli_bridge-${VER}.tar.gz" \
  --title "Blender CLI Bridge $TAG" --generate-notes
gh release view "$TAG"
```

补换资产用 `gh release upload "$TAG" <文件> --clobber`（须确认）；不改写已发布 tag。发布后保留 `dist/` 产物。手工安装：`uv tool install --force <whl路径>`，再 `blender-cli install-addon`（插件）和 `blender-cli install-skills`（skill）并在 GUI 启用插件。

## GUI 联调速查

4.0+ GUI 安装插件并勾选启用、`Save Preferences`，侧边栏确认 `running`（默认 `19876`；改插件 `.py` 须重启或重勾选）。激活 `.venv` 后 `up` → `status` → `scene` → `exec` → `shot` 读图非黑；验收连拍图像数不增、超时 `exec` 不重跑、`status` 快速报 `busy` 后恢复、`down` 清理。
