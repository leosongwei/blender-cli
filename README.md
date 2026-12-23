# blender-cli-bridge

用 `blender-cli` 命令行驱动本机**正在运行的 Blender GUI**：执行 Python（`bpy`）建模/材质/灯光/动画脚本、查看场景摘要、保存 3D 视口截图，供终端脚本或任意 coding agent 直接调用。

许可：GPL-3.0-or-later（见 [LICENSE](LICENSE)）。零遥测、零使用统计、零自动版本检查联网、零云服务调用。

## 参考项目

- [ahujasid/mcp-for-blender](https://github.com/ahujasid/mcp-for-blender)

本项目独立编写，**不依赖、不引用、不打包**参考项目的代码或 Python 包，也不使用 MCP / FastMCP 协议或 SDK。若机器上同时安装了其他 Blender 远程控制插件，请给它们和本插件分配不同的 TCP 端口（本插件默认 `19876`）。

## 安装

### 1. 环境准备

- **Blender 4.0 或更新版本，以 GUI 模式运行**（插件不支持 `blender -b` 后台模式；无物理桌面但需要窗口环境时可使用 `xvfb-run -a blender`）。
- Python `>= 3.11`（运行 `blender-cli` 的环境）。
- [`uv`](https://docs.astral.sh/uv/)（安装与管理本项目 Python 包）。
- `tmux`（**可选**，默认不需要）：`blender-cli up` 默认直接启动脱离当前终端的后台服务进程；只有显式加 `--tmux` 在 tmux 会话里运行时，才需要先安装 `tmux`。

### 2. 安装 `blender-cli` 命令行工具

在仓库根目录执行，任选一种方式：

**方式 A：安装为 uv 全局工具（日常任意目录直接敲 `blender-cli`，推荐）**

```bash
uv tool install .

# 如果正在开发、希望改代码后不用重装：
uv tool install --editable .

# 如果提示找不到 blender-cli，把工具 bin 目录加进 shell PATH 后重开终端：
uv tool update-shell
```

**方式 B：使用仓库内的 `.venv`（本地联调方便）**

```bash
uv sync

# 直接用 uv run 前缀：
uv run blender-cli --help
uv run blender-cli-server --help

# 或先激活虚拟环境，之后直接敲 blender-cli：
source .venv/bin/activate
blender-cli --help
```

**方式 C：用仓库 `dist/` 里现成的 wheel 手工安装（免进项目目录）**

仓库的 `dist/` 目录会保留构建好的 wheel 包，也可以自己执行 `uv build` 重新生成（或从 GitHub Release 下载 `.whl`）。手工安装：

```bash
# dist/ 中只保留当前版本 wheel 时可直接用通配符；也可以把文件名写全
uv tool install --force dist/blender_cli_bridge-*.whl
# 安装后可在任意目录直接运行 blender-cli；升级后重跑此命令并 blender-cli down && blender-cli up
```

> 提示：`up` 启动后台常驻服务时会使用当前 `blender-cli` 所属的 Python 解释器，因此请保持 `up` 和后续命令使用同一种运行方式（例如始终用激活后的 `.venv`，或始终用 `uv tool install` 后的全局 `blender-cli`）。非 editable 安装后若更新了代码，重新执行 `uv tool install --force .` 并运行 `blender-cli down && blender-cli up`。

### 3. 安装 Blender 插件

安装命令只有一个文件 `blender_cli_addon.py`：

```bash
blender-cli install-addon
```

目标目录解析顺序：

1. `--addons-dir PATH` 参数（也可用环境变量 `BLENDER_ADDONS_DIR`）；
2. 平台 Blender 用户目录下**已存在的最高版本号目录**：
   - Linux：`~/.config/blender/<X.Y>/scripts/addons`
   - macOS：`~/Library/Application Support/Blender/<X.Y>/scripts/addons`
   - Windows：`%APPDATA%\Blender Foundation\Blender\<X.Y>\scripts\addons`

**多个 Blender 版本并存或目录不在默认位置时**，请显式指定目标版本的 addons 目录。例如机器上同时有 `3.6` 和 `4.5` 配置目录、实际要用 Blender 4.5：

```bash
mkdir -p ~/.config/blender/4.5/scripts/addons
blender-cli install-addon --addons-dir ~/.config/blender/4.5/scripts/addons
```

Flatpak 安装的 Blender 用户目录通常在 `~/.var/app/org.blender.Blender/config/blender/<X.Y>/scripts/addons`，同样用 `--addons-dir` 指向它。

**Steam 版 Blender 同样适用（已在 Steam Linux 版 5.3.1 实测）**：原生 Steam 版的用户目录也是 `~/.config/blender/<X.Y>/`（例如 `~/.config/blender/5.3/`），直接运行默认的 `blender-cli install-addon` 会自动装进该目录；不要把文件放进 `steamapps/...` 安装目录，避免 Steam 更新覆盖。

**最通用的手动安装方式**（不依赖任何目录检测，适用于 Flatpak/自定义路径/尚未生成的版本目录）：

```bash
blender-cli install-addon --print-path
```

这条命令只打印仓库内 `blender_cli_addon.py` 的绝对路径。复制该路径，在 Blender 中打开：

`Edit → Preferences → Add-ons` → 右上角 `Install...`（部分版本显示 `Install from Disk...`）→ 选择这个文件。

常用参数：

- `--addons-dir PATH`：指定 addons 目录（目录需已存在，见上方 `mkdir -p` 示例）。
- `--no-overwrite`：目标 `blender_cli_addon.py` 已存在时不覆盖（仍会刷新路径指针，见下）。
- `--print-path`：只打印源插件文件路径，不复制文件、不写任何状态文件。
- 若默认目录都找不到且未指定 `--addons-dir`，命令会退出码 `2` 并打印上述手动安装指引，不会乱建版本目录。

**`install-addon` 的附带作用**：执行时会在当前项目目录准备 `.blender_cli/` 目录，并在插件同目录写入一个纯文本路径指针文件 `blender_cli_state_dir.txt`（内容就是该项目 `.blender_cli/` 的绝对路径）。插件据此把自身运行状态写到**该项目目录内**，方便 `doctor` 读取报错。想让插件绑定哪个项目，就在那个项目目录下执行 `install-addon`；`--print-path` 不建目录也不写指针。

**更新版本后的完整刷新流程（重装 whl → 刷新插件 → 刷新 skill）**：

在目标项目目录下执行（确保 `install-addon` 把指针绑定到当前这个项目）：

```bash
uv tool install --force /path/to/dist/blender_cli_bridge-0.2.0-py3-none-any.whl
cd /path/to/your/project
blender-cli install-addon
blender-cli install-skills
```

然后在 Blender 中**重启一次**，或在 Add-ons 里**取消勾选再重新勾选** `Interface: Blender CLI Bridge`（并 `Save Preferences`），确保 Blender 加载新插件代码；之后新装的 skill 在新开的 agent 会话里生效。

### 4. 在 Blender 中启用插件（必做）

**如果 Blender 在 `install-addon` 之前就已打开，且此前没有 `scripts/addons` 目录**（CLI 第一次创建了它），此时直接勾选可能报 `Add-on not loaded: "blender_cli_addon", cause: No module named 'blender_cli_addon'`——这是因为新目录在 Blender 启动时还没加入模块搜索路径。**重启一次 Blender 再勾选即可正常加载。**

**新安装的插件不会自动启用**，必须在 GUI 里勾选一次：

1. 打开 Blender → `Edit → Preferences → Add-ons`。
2. 搜索 `Blender CLI`。
3. 勾选 **`Interface: Blender CLI Bridge`**。
4. 点击左下角 `Save Preferences`（保存偏好），以后每次启动 Blender 会自动启用并监听默认端口 `19876`。
5. 切回 3D 视口，按 `N` 打开右侧边栏 → 点 **`Blender CLI`** 标签页：
   - 面板显示 `Status: running (127.0.0.1:19876)` 即正常。
   - 若显示 `stopped`，点击 `Start Server`。

插件偏好项（在 Preferences → Add-ons 展开 `Blender CLI Bridge` 可改）：

| 偏好项 | 默认值 | 说明 |
|---|---|---|
| `Port` | `19876` | 本机监听端口（`1024..65535`） |
| `Auto-start on Blender load` | 开启 | 启用插件或加载 `.blend` 后自动启动监听 |
| `Bind Address` | `127.0.0.1` | 只允许 loopback 地址（`127.0.0.1` / `localhost`）；填 `0.0.0.0` 或局域网 IP 会被拒绝启动并在面板报错 |

重新加载插件的注意点：

- **只改了端口偏好**：在侧边栏面板点 `Stop Server` 再点 `Start Server` 即可重绑端口。
- **覆盖了 `blender_cli_addon.py` 文件本身**：磁盘文件变化不会自动替换 Blender 内存中已加载的旧模块。请**重启 Blender**，或在 Add-ons 里**取消勾选再重新勾选**该插件，确保运行新代码。
- 插件偏好默认自启；手动点过 `Stop Server` 后，本次会话内不会因为加载 `.blend` 又自动启动，点 `Start Server` 或重开 Blender 即可恢复。

## 用法

### 1. 快速联调流程

确认 Blender GUI 已打开、插件已勾选启用且 `Blender CLI` 面板为 `running`（默认端口 `19876`），然后在终端执行：

**① 启动后台 bridge（幂等，已启动会直接复用）**

```bash
blender-cli up
```

正常输出示例：

```text
bridge started: http://127.0.0.1:18976 (pid=12345, blender target: 127.0.0.1:19876, state_dir=/path/to/project/.blender_cli)
blender addon: ready (127.0.0.1:19876, version=5.3.1)
```

再次运行会输出 `bridge already running: ...` 并退出 `0`。说明：

- `up` 默认直接启动脱离当前终端的后台进程（不依赖 tmux，也不需要手动设置 `XDG_RUNTIME_DIR`）。连接信息/token 和日志保存在**当前项目目录 `.blender_cli/`** 下；在项目的子目录执行后续命令会自动向上找到同一个 `.blender_cli/`，多个沙箱/会话共享同一项目目录时也能找到同一 bridge。
- `up` 会顺带探测一次插件：如果显示 `blender addon: ready` 就可以直接建模；如果只显示 `bridge started` 但 stderr 有 `warning: bridge 已启动，但 Blender 插件尚未就绪`，请先看后面的诊断，不要盲目发建模脚本。
- 如果默认 HTTP 端口 `18976` 已被别的进程（例如旧 bridge 残留）占用且不属于当前项目，默认自动改用空闲端口并把真实端口写进 `.blender_cli/default.json`，后续命令无需关心端口。
- 想改用 tmux 运行时加 `--tmux`（此时需要先安装 tmux）。想让 `up` 顺便覆盖安装/更新插件文件可加 `--ensure-addon`（若沙箱禁止写 Blender 用户目录，请在有权限的终端执行 `install-addon`）。
- `blender-cli down` 通过项目 `.blender_cli/` 里的状态与地址停止对应 bridge（即使后续在另一个沙箱或项目子目录执行也能停掉），幂等返回 `bridge stopped`。

**② 确认能连上 Blender 与故障诊断**

```bash
blender-cli status
blender-cli doctor          # 一站式诊断（加 --json 输出单个 JSON）
```

正常 `status` 输出示例（退出码 `0`）：

```text
bridge: ok (url=http://127.0.0.1:18976, target=127.0.0.1:19876)
blender: ready (version=5.3.1, scene=Scene)
  connected=yes, busy=no, commands=0
```

如果显示 `blender: unreachable`（退出码 `3`），**不要反复重试 `exec` 或 `shot`**。`status` 本身就会带上 `diagnosis [...]` 和可用的 `addon last_error` / `Try:` 提示；运行 `blender-cli doctor` 看更完整的汇总（bridge 是否在跑、Blender GUI 进程是否存在、插件文件是否安装、端口是否响应、插件报错）。常见 `diagnosis` 代码：

- `BLENDER_NOT_RUNNING`：Blender GUI 没在运行，先启动 GUI 版 Blender（不要加 `-b`）。
- `USER_STOPPED` / `AUTO_START_DISABLED`：插件被手动 Stop 或关闭了自动启动，需在面板点 `Start Server`，或由用户在 Blender Python Console 执行 `import bpy; bpy.ops.blender_cli.start_server()`。
- `BIND_PORT_IN_USE`：端口被占用（例如旧 Blender 还在退出或另一个实例占用了 `19876`）。插件会**每 2 秒自动重试一次（最多约 60 秒）**，占用解除后自动恢复监听，一般稍等几秒再 `status` 即可。
- `PORT_MISMATCH`：检测到有插件实例在别的端口监听（如 `19877`），按提示执行 `blender-cli up --restart --blender-port <端口>`。
- `ADDON_NOT_ENABLED_OR_NO_STATUS` 等未启用/无状态上报提示：确认 Add-ons 已勾选启用并 `Save Preferences`；若刚运行过 `install-addon` 更新插件代码，需重启 Blender 或取消勾选再勾选。若还没有任何项目状态文件可读，`doctor` 会在建议里给出 Python Console 一行启动命令，报错会直接显示在 Blender GUI。

自启动纪律：插件自启动失败会自动每 2 秒重试（约 60 秒窗口）；**如果你手动点了面板 `Stop Server`，本次会话不会自动重启**（尊重手动 Stop）。`down` 在 bridge 未运行时也会正常返回 `0`，不会创建目录或残留进程。

**③ 查看场景摘要**

```bash
blender-cli scene --limit 50
blender-cli scene --limit 50 --filter Cube
```

返回场景名、当前帧、对象总数、材质总数、顶层集合名，以及前 `limit` 个匹配对象的名称、类型、位置、世界尺寸 `dimensions`、可见性和材质槽名；`total_matching` 大于 `returned` 说明结果被 `limit` 截断了（`limit` 范围 `1..500`）。

**④ 执行建模脚本（首选 heredoc，避免 shell 引号转义问题）**

```bash
blender-cli exec <<'EOF'
import bpy

# 删除默认立方体（按名字判断，脚本重复执行也不易堆叠）
old = bpy.data.objects.get("Cube")
if old:
    bpy.data.objects.remove(old, do_unlink=True)

bpy.ops.mesh.primitive_cube_add(size=2.0, location=(0, 0, 1))
obj = bpy.context.active_object
obj.name = "RedCube"

mat = bpy.data.materials.get("RedMat") or bpy.data.materials.new("RedMat")
mat.use_nodes = True
bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
bsdf.inputs["Base Color"].default_value = (0.8, 0.05, 0.05, 1.0)
mat.diffuse_color = (0.8, 0.05, 0.05, 1.0)  # 让默认 SOLID 实体视口也直接显示红色
if not obj.data.materials:
    obj.data.materials.append(mat)
else:
    obj.data.materials[0] = mat

print("created:", obj.name, "location=", tuple(round(v, 3) for v in obj.location), "dimensions=", tuple(round(v, 3) for v in obj.dimensions))
EOF
```

脚本跑完后 Blender 窗口里会出现 `RedCube`，退出码 `0`，终端 stdout 打印 `created: ...`。

**⑤ 截图并用读图工具查看**

```bash
IMG=$(blender-cli shot --max-size 1000)
echo "$IMG"
```

- 默认把 PNG 保存到**当前工作目录** `.blender_shots/` 下（方便各种沙箱内的 agent 读取）。
- `shot` 的 stdout **只有一行最终 PNG 绝对路径**，所以 `$IMG` 可以直接交给 agent 的读图工具（如 `read`）或图片查看器打开；分辨率、截图方式和耗时打印在 stderr。
- 指定输出路径：`blender-cli shot --out /path/to/view.png --max-size 1200`。
- 日常检查建议 `--max-size 800`~`1000` 节省看图开销，需要看细节再调大（范围 `64..4096`）。
- 重要建模改动后建议截图看图验证，不要只靠想象判断坐标和构图。

### 2. `exec` 的代码来源与输出规则

代码来源优先级：`-f FILE` > 位置参数 `CODE`（`"-"` 表示读 stdin）> 标准输入 stdin（管道或 heredoc）。

```bash
# heredoc
blender-cli exec <<'EOF'
import bpy
print("scene:", bpy.context.scene.name)
EOF

# 文件
blender-cli exec -f script.py

# 单行
blender-cli exec 'import bpy; print(len(bpy.data.objects))'

# 从管道读入（等价 stdin）
cat script.py | blender-cli exec -
cat script.py | blender-cli exec -
```

（不带位置参数也不加 `-f` 时直接 `cat script.py | blender-cli exec` 同样会读 stdin；裸敲 `blender-cli exec` 且 stdin 是交互终端时会打印用法提示并退出 `2`。）

默认文本模式输出纪律：

- **stdout 严格只输出脚本自己的 `print` 内容**，可直接接管道（如 `blender-cli exec 'import bpy, json; print(json.dumps(len(bpy.data.objects)))' | jq .`）。
- 脚本的 `stderr`、异常信息、traceback、截断提示都在 **stderr**。
- 脚本中途抛异常时，**异常前已经 `print` 的内容照样保留在 stdout**，traceback 中文件名为 `<blender-cli>`、行号对应你的脚本行号，方便定位；此时退出码 `1`。
- 脚本没 `print` 任何内容但成功时，stderr 会有一行 `ok (no stdout output)`，stdout 为空。
- 脚本里调用 `sys.exit()` 只会中止当前脚本并在 stderr 报告，不会退出 Blender。

`exec` 选项：

| 选项 | 默认 | 说明 |
|---|---|---|
| `--timeout SEC` | bridge 默认 `120` 秒 | 单次业务超时秒数；超时退出码 `4` |
| `--max-chars N` | `20000` | stdout/stderr/traceback 各自最大字符数（`100..200000`），超出截断并在 stderr 提示 |
| `--no-wait` | 关闭 | 若已有别的命令正在占用同一 Blender，立即失败（HTTP `409`）退出 `7`，不排队等锁 |
| `--json` | 关闭 | stdout 改为输出完整结构化 JSON（含 `result.stdout`、`result.exception` 等） |

### 3. 子命令总览与常用选项

```text
blender-cli install-addon [--addons-dir PATH] [--no-overwrite] [--print-path]
blender-cli install-skills [--project-dir DIR | --skills-dir DIR] [--no-overwrite]
blender-cli up [--name NAME] [--port PORT] [--blender-host H] [--blender-port BP] [--restart] [--tmux] [--ensure-addon]
blender-cli down [--name NAME]
blender-cli status [--json] [--probe | --no-probe]
blender-cli doctor [--json] [--blender-host H] [--blender-port BP]
blender-cli exec [CODE] [-f FILE] [--timeout SEC] [--max-chars N] [--no-wait] [--json]
blender-cli scene [--limit N] [--filter TEXT] [--timeout SEC] [--json]
blender-cli shot [--out PATH] [--max-size PX] [--timeout SEC] [--json]
blender-cli call TYPE [--params JSON | --params-file PATH] [--timeout SEC] [--json]
blender-cli logs [-n LINES] [--name NAME]
```

补充说明：

- **`--name` 位置灵活**：`blender-cli --name projA status` 与 `blender-cli status --name projA` 等价；也可用环境变量 `BLENDER_BRIDGE_NAME=projA` 指定。`name` 只能是 `[A-Za-z0-9_-]{1,40}`。
- **`status --no-probe`**：只查 bridge 当前记录的状态，不主动向 Blender 发探测包，适合极低延迟查看；默认 `--probe` 会做一次轻量 ping 确认真实在线情况，Blender 主线程忙时也能快速返回 `busy`。
- **`scene` 的 stdout**：默认就是格式化 JSON 的 `result`（方便直接 `jq`），`--json` 输出带 `ok`/`elapsed_ms` 的外层信封。
- **`call TYPE`**：直接调用插件命令类型的透传口子，用于扩展调试，例如 `blender-cli call info --params '{}'`。`--params` 必须是 JSON 对象，否则退出码 `2`。
- **`logs [-n N]`**：打印项目 `.blender_cli/` 下 `<name>.log` 的最后 `N` 行（默认 `100`），日志里没有你的脚本正文或 token；日志文件不存在时打印提示并返回 `0`。
- **`doctor`**：只读诊断 bridge 与插件连通性，即使 bridge 没启动或 `.blender_cli/` 不存在也能运行，且**不会在项目外写任何文件**。退出码：`0` 表示 bridge 与插件都已就绪；`3` 表示 Blender 插件侧未就绪；`5` 表示插件端口正常但 bridge 未运行（跑 `blender-cli up` 即可）。
- **运行文件目录汇总（默认全在项目内）**：连接状态/token、日志、锁文件、插件状态 `addon-<pid>.json` 都在项目 `.blender_cli/`（已加入 `.gitignore`）；截图在 `.blender_shots/`；项目 skill 在 `.agents/skills/`。如需自定义运行目录，可显式设置环境变量 `BLENDER_CLI_STATE_DIR=<目录>`（对所有子命令和 `install-addon` 生效，请各命令保持一致）。
- **手动前台调试服务端（可选）**：平时直接用 `up`/`down`。如需前台看服务端输出，可在项目目录运行 `blender-cli-server --name default --port 18976 --blender-port 19876 --state-dir "$(pwd)/.blender_cli"`（Ctrl-C 停止并自动清理状态文件；token 只写进 0600 状态文件）。请直接用 `blender-cli-server` 运行，不要额外套多进程启动器。

### 4. 多 Blender 实例与多 session 并行

默认所有 session 共用 `default` bridge，连到同一个 Blender 的同一个场景：连接层面命令会串行执行，但**业务上两个会话同时改同一个场景仍会互相覆盖**，请勿让两个会话同时改同一份场景。

需要真正并行时：

1. 启动多个 Blender GUI 实例。
2. 在每个实例的 `Preferences → Add-ons → Blender CLI Bridge` 里设置不同端口（例如 `19876`、`19877`），并各点一次 `Stop Server` → `Start Server`（或重启该实例）使端口生效。
3. 分别启动各自的 bridge，后续命令带上对应 `--name`：

```bash
blender-cli up --name projA --blender-port 19876
blender-cli up --name projB --blender-port 19877

blender-cli --name projA status
blender-cli --name projA exec 'import bpy; bpy.context.scene.name = "ProjA"; print(bpy.context.scene.name)'

blender-cli --name projB scene
blender-cli status --name projB

# 或在 shell 会话里固定导出环境变量：
export BLENDER_BRIDGE_NAME=projA
blender-cli status
```

- `default` 的 HTTP 端口默认 `18976`；非 `default` 的 `--name` 若不传 `--port` 会自动分配空闲端口并记录，多个 bridge 不会撞端口。
- 如果 default 的 `18976` 被占用，可以执行 `blender-cli up --port 0` 使用自动分配的空闲端口（后续 `status`/`exec` 会自动找到正确端口）。
- 正常任务结束后**不需要** `blender-cli down`，bridge 空闲常驻即可供后续会话复用。只有修改了服务端代码、行为异常或明确想关闭时才运行 `blender-cli down`。`up --restart` 会主动停掉同名旧 bridge 后重新拉起。

### 5. 长任务、超时与重试纪律（重要）

Blender 主线程执行 Python 时**无法被外部安全强杀**。超时只是调用方不再等结果，Blender 里正在跑的那段代码**可能仍在继续执行或已执行了一部分**。

当 `exec` 超时（退出码 `4`）或你中途按 Ctrl-C 中断：

1. **立刻不要重发同一段建模代码**（否则极易重复建物体、重复叠加修改器）。断开的连接上尚未开始排队的命令会被跳过，但已经在跑的那段会跑完。
2. 立刻运行 `blender-cli status` 看是否 `busy` 及 `in_flight` 里的 `running_for` 秒数；若仍 `busy`，每隔 `10~20` 秒再查一次直到不再 `busy`。
3. 不再 `busy` 后，先用 `blender-cli scene --filter ...` 或只读小脚本（打印相关对象数量、坐标、尺寸）确认脚本执行到了哪一步，再决定补做剩余部分还是回滚。
4. 写脚本时养成幂等习惯：创建前先按名字查旧对象并复用或删除，修改器/材质尽量复用，打印每步关键数值。

**清空场景的安全做法**：先确认当前 `.blend` 未保存改动已妥善处理并得到用户同意，然后运行：

```bash
blender-cli exec 'import bpy; bpy.ops.wm.read_homefile(use_empty=True); print("reset to empty scene")'
```

**严禁使用 `bpy.ops.wm.read_factory_settings()`**：它会重置用户偏好并卸载插件导致连接断开，插件也会直接拒绝执行包含该调用的代码并返回错误指引。

建模实用提醒：

- 每次脚本只做一小步，多 `print` 对象名、坐标与 `obj.dimensions`；导入外部模型后先确认尺度和包围盒，不要默认模型单位是米。
- 找 Principled BSDF 用 `n.type == "BSDF_PRINCIPLED"`，不要按显示名字匹配（中文界面下显示名会被本地化）；颜色改 shader 节点输入 `inputs["Base Color"]`。
- 枚举值（如渲染引擎 `render.engine`）不确定时先查 RNA 枚举列表，例如 `bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items`，不要硬猜字符串。
- 视口截图跟随当前 3D 视口的 shading/视角；优先保持常用实体（`SOLID`）或材质预览（`MATERIAL`）模式截图，`RENDERED` 渐进渲染视图在离屏截图下可能无法立即给出稳定画面。

### 6. 退出码与排障速查

| 退出码 | 含义 | 下一步动作 |
|---|---|---|
| `0` | 成功（`status` 显示 `busy` 时也返回 `0`，表示 bridge 正常只是主线程在忙） | 正常继续；`busy` 时等一等再查 |
| `1` | `exec` 脚本抛异常 | 看 stderr 的 `PythonError` 和 `<blender-cli>` 行号；若已部分执行，把修正版写成幂等形式再重发 |
| `2` | 参数错误（空代码、坏 JSON、非法 `name` 等）或插件参数校验失败 | 检查命令参数、`--params` JSON、`install-addon` 路径 |
| `3` | Blender 不可达、通信断流或插件命令级错误（`BLENDER_UNREACHABLE` / `UPSTREAM_BROKEN` / `ADDON_ERROR`；`doctor` 下表示插件未就绪） | 先 `blender-cli doctor` 或看 `status` 的 `diagnosis` / `last_error`；若曾断流按超时纪律先查场景 |
| `4` | 超时（bridge `UPSTREAM_TIMEOUT` 或客户端 HTTP 超时） | **严禁直接重发代码**；循环 `status` 等不再 busy 后查场景确认执行结果 |
| `5` | 连不上 bridge（未启动或项目 `.blender_cli/` 中无状态文件） | 运行 `blender-cli up`；起不来则 `blender-cli logs -n 50` 或 `doctor` 看原因 |
| `6` | 鉴权失败或来源被拒（`401` / `403`） | 不要手传错误的 `--token`/`--url`，用项目目录默认寻址；必要时 `blender-cli down && blender-cli up` |
| `7` | `UPSTREAM_BUSY`（`--no-wait` 撞上占用或排队等锁超时） | `blender-cli status` 查看 `in_flight`，错峰稍后执行，不要并发改同一场景 |
| `8` | `up` 启动失败 | 运行 `blender-cli logs -n 50`（读项目 `.blender_cli/` 下日志）；显式 `--port` 冲突可换 `--port 0` 或 `--name` |
| `9` | bridge/CLI 内部未预期错误（已转为单行错误，不会输出内部 traceback） | 运行 `blender-cli logs -n 100` 或 `doctor` 排查 |

补充排查：

- 报权限/目录问题：`install-addon --print-path` 拿文件路径，直接在 Blender GUI `Install from Disk...` 手动安装。CLI 本身的本地文件错误（例如只读目录）只会输出干净的 `Error [LOCAL_FS_ERROR]` 或 `--json` 错误对象，不会抛 Python 堆栈。
- `blender-cli` 找不到插件或面板没有 `Blender CLI` 标签：确认是在 3D 视口按 `N`（不是其他编辑器），且 Add-ons 里勾选的是 `Interface: Blender CLI Bridge`。
- 同机有代理环境变量不影响连接（客户端固定直连本机 `127.0.0.1`）。
- **在沙箱（如 bwrap，把 `/run/user/...` 挂成只读、`/tmp` 挂成私有目录）里使用**：直接在目标项目目录执行 `blender-cli up`，之后**不要给单条命令临时加不同的 `XDG_RUNTIME_DIR`**，所有子命令（`status`/`logs`/`exec`/`shot`/`down`/`doctor`）都会统一读写项目 `.blender_cli/` 并找到截图目录 `.blender_shots/`。跨会话共享同一个 bridge 时，请在同一个项目根目录（或其子目录）运行命令。

### 7. 安全与使用边界

- **这不是沙箱**：`exec` 会在 Blender 主线程里以当前桌面用户权限执行任意 Python，能读写磁盘文件、启动子进程、访问网络。即便调用方的 agent 运行在文件沙箱（如 bwrap）里，**已经运行在宿主上的 Blender GUI 进程也不受那个沙箱约束**。
- 使用时不要把不可信来源的脚本直接喂给 `exec`；不要读写与任务无关的私人文件（如 `~/.ssh`、密钥或凭据文件）；未经用户明确同意不要覆盖原有 `.blend` 文件或丢弃未保存改动（需要保存时用另存新文件路径）。
- **网络安全默认收敛**：插件强制只监听 loopback 地址（拒绝 `0.0.0.0` 和局域网地址）；bridge HTTP 默认只绑定本机 `127.0.0.1`，并自动启用随机访问密钥（token）鉴权。token 由 `up` 自动产生、保存在项目 `.blender_cli/` 下权限为 `0600` 的状态文件中（`.blender_cli/` 本身为 `0700` 且已加入 `.gitignore`，注意不要提交或外传），CLI 会自动读取，不需要手动传递，也不会出现在后台进程启动参数里。请勿随意把 `--host` 指向非回环地址开放给局域网（确有需要必须显式加 `--allow-remote`，风险自负）。
- 本机多人/多租户不可信环境下，同机其他进程若拿到你的用户身份仍可操作你的 Blender；请在可信本机使用。

### 8. 给 coding agent 安装 Blender Skill

用 `blender-cli install-skills` 可以把自带的 `blender` 技能直接装进目标位置（无需 clone 仓库，装的是哪份 `blender-cli` 就用哪份内置技能）。

**项目级安装（默认）**：进入目标项目目录执行，会自动创建并写入 `<项目目录>/.agents/skills/blender/SKILL.md`：

```bash
cd /path/to/your/project
blender-cli install-skills
```

**用户级安装（对所有项目生效）**：用 `--skills-dir` 直接指定 agent 的 skills 目录：

```bash
# 通用 agent skills 目录
blender-cli install-skills --skills-dir ~/.agents/skills

# 如果用的是 Claude Code
blender-cli install-skills --skills-dir ~/.claude/skills
```

常用参数与行为：

- 不加任何参数：安装到当前工作目录的 `.agents/skills/blender/`。
- `--project-dir PATH`：指定项目根目录（效果等同于进入该目录执行默认安装），等价于写到 `PATH/.agents/skills/blender/`。
- `--skills-dir PATH`：直接指定 skills 根目录（与 `--project-dir` 二选一，不能同时传），写入 `PATH/blender/`。
- 默认会覆盖目标 `blender` 技能里的同名文件（方便升级技能到最新版），**不会动同目录下的其他技能**；传 `--no-overwrite` 则目标已存在时跳过。
- 安装后如果 agent 会话已经在运行，重新加载 skills 或**新开一个会话**即可看到 `blender` 技能。
