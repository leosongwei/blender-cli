---
name: blender
description: Control a running Blender GUI on this machine via blender-cli (execute bpy Python, query scene, capture viewport screenshots). Use when the user asks to create, modify, inspect, or render 3D models/scenes in Blender.
---

# Blender CLI 操作指南

`blender-cli`（一次性 CLI）→ 后台常驻的 `blender-cli-server`（HTTP bridge，默认直接后台运行，`--tmux` 可选）→ Blender GUI 内的插件（默认 TCP `127.0.0.1:19876`）；建模代码在**用户打开的 Blender GUI 主线程**里执行，插件不支持 `blender -b` 后台模式。

## 安装与刷新本 Skill（供 agent 加载）

- 项目级（默认写到当前目录的 `.agents/skills/blender/`）：在目标项目目录执行 `blender-cli install-skills`（或加 `--project-dir /path/to/project` 指定项目）。
- 用户级：执行 `blender-cli install-skills --skills-dir ~/.agents/skills`（Claude Code 可用 `--skills-dir ~/.claude/skills`）。
- **更新版本后的完整刷新流程**（重装 whl 后在目标项目目录执行，确保插件和 skill 都来自新版包）：
  ```bash
  uv tool install --force <新版 whl 路径>
  cd <目标项目目录>
  blender-cli install-addon
  blender-cli install-skills
  ```
  然后让用户在 Blender 里重启一次，或在 Add-ons 里取消勾选再重新勾选 `Interface: Blender CLI Bridge`（仅面板 Stop/Start 不会重新加载 Python 模块）。若当前沙箱不允许写 Blender 用户插件目录，由用户在可写终端执行上述安装命令。

## 运行时文件位置（沙箱友好）

- bridge 的连接信息/token、日志和锁文件默认都在**当前项目目录的 `.blender_cli/`** 下（在子目录执行会自动向上找到已有的 `.blender_cli`）；截图 PNG 默认在项目 `.blender_shots/` 下。
- 不依赖 `XDG_RUNTIME_DIR` 或 `/tmp`，因此 `/run/user/...` 只读、`/tmp` 私有挂载不影响后续命令。无需手动设置环境变量，**在同一项目目录下直接连续运行子命令即可**。`up` 默认不需要 tmux；只有显式加 `--tmux` 才使用 tmux。
- 插件也会把自身运行状态（是否在监听、`last_error`、重试次数等）写到项目 `.blender_cli/addon-<pid>.json`（若指针配置可用；写盘失败不会影响插件运行）。TCP 连通时 `doctor` 还会直接在线查询插件内存状态。

## 快速启动流程

1. 启动常驻 bridge（幂等，已在跑会直接复用，会自动把状态写到项目 `.blender_cli/`）：
   ```bash
   blender-cli up
   ```
   - `up` 最后会额外报告插件状态：看到 `blender addon: ready` 才能直接建模；若看到 `warning: bridge 已启动，但 Blender 插件尚未就绪`，不要直接发建模脚本，先走第 2 步诊断。
2. 检查与诊断：
   ```bash
   blender-cli status
   blender-cli doctor          # 汇总 bridge、Blender 进程、插件文件、端口与插件 last_error；--json 可解析
   ```
   - `blender: ready`（退出码 `0`）：可以开始操作。`busy`（退出码 `0`）：有别的命令在跑，先等它结束。
   - `blender: unreachable`（退出码 `3`）或 `doctor` 非 0：**不要反复重发 `exec`/`shot`**。先看 `doctor` 的 `blender process` 和 `diagnosis [<code>]`：
     - `BLENDER_NOT_RUNNING`：Blender GUI 没在运行，请用户打开 Blender（不是 `-b`）。
     - `USER_STOPPED` / `AUTO_START_DISABLED`：插件被手动 Stop 或关闭了自启，需要用户在面板点 Start Server，或在 Blender Python Console 执行 `import bpy; bpy.ops.blender_cli.start_server()`。
     - `BIND_PORT_IN_USE`：插件会每 2 秒自动重试（启动窗口约 60 秒内）；多半是另一个 Blender 实例或刚退出的旧进程还占着端口，按诊断提示处理或稍后查看 `doctor`。
     - `PORT_MISMATCH`：有插件实例在别的端口监听，按提示 `blender-cli up --restart --blender-port <端口>` 连接正确端口。
     - 未启用/未安装：引导用户在 Add-ons 勾选 `Interface: Blender CLI Bridge` 并 `Save Preferences`（未装插件先 `install-addon`；首次新建 addons 目录或刚更新插件文件后需重启一次 Blender）。

## 核心命令与示例

### 执行 Python（首选 heredoc，彻底避开 shell 引号转义）

```bash
blender-cli exec <<'EOF'
import bpy

old = bpy.data.objects.get("Cube")
if old:
    bpy.data.objects.remove(old, do_unlink=True)

bpy.ops.mesh.primitive_cube_add(size=2.0, location=(0, 0, 1))
obj = bpy.context.active_object
obj.name = "RedCube"

mat = bpy.data.materials.new("RedMat")
mat.use_nodes = True
bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
bsdf.inputs["Base Color"].default_value = (0.8, 0.05, 0.05, 1.0)
mat.diffuse_color = (0.8, 0.05, 0.05, 1.0)  # SOLID 实体视口用这个颜色
obj.data.materials.append(mat)

print("created:", obj.name, "location=", tuple(round(v, 3) for v in obj.location), "dimensions=", tuple(round(v, 3) for v in obj.dimensions))
EOF
```

其他传代码方式：

```bash
blender-cli exec -f script.py
blender-cli exec 'import bpy; print(bpy.context.scene.name)'
cat script.py | blender-cli exec -
```

`exec` 默认文本模式下 stdout **只包含脚本自己的 `print` 输出**，可以直接接管道（如 `| jq`）；脚本 `stderr`、异常与 traceback、诊断信息都在 stderr。退出码 `0` 成功，`1` 脚本异常。

### 查看场景与截图

```bash
blender-cli scene --limit 50
blender-cli scene --limit 50 --filter Cube
IMG=$(blender-cli shot --max-size 1000)
echo "$IMG"
```

拿到 `$IMG`（默认位于当前工作目录 `.blender_shots/` 下的 PNG 绝对路径）后，**用 agent 自己的读图工具（如 `read`）读取图片查看实际画面**。不要只靠想象判断坐标和构图，每次重要改动后截图验证。

### 查看 busy 状态

```bash
blender-cli status                # 主动 ping，输出 ready / busy / unreachable
blender-cli status --no-probe     # 只查 bridge 内存状态，完全不等 Blender
blender-cli status --json
blender-cli logs -n 100           # 查看 bridge 日志尾部
```

## Blender 建模方法论

- **小步快跑**：每次脚本只做一小步并 `print` 关键数值（对象名、坐标、包围盒 `dimensions`、数量、成功标志）。脚本中途失败时，前面已打印的 stdout 仍会返回，可据此定位执行到了哪一步。
- **脚本相互独立**：每次 `exec` 使用全新命名空间，不要依赖上一次 `exec` 里定义的 Python 全局变量；持久状态放在 Blender 场景数据（`bpy.data`）里。修正重跑时用名字先查旧对象并复用或先删旧对象再建，避免堆出 `.001`、`.002`。
- **上下文与操作符**：简单场景构造优先用 `bpy.data` / `bmesh`（不依赖上下文）；用 `bpy.ops` 后如需设置选中态或模式，显式设置 active object 并注意回到 `OBJECT` 模式。涉及窗口上下文的代码尽量放在 3D 视口可理解的简单流程中。
- **材质与节点防错**：
  - 找 Principled BSDF 用节点类型 `n.type == "BSDF_PRINCIPLED"`，不要按显示名字（中文界面下名字会被本地化）。
  - 颜色改 shader 节点输入 `bsdf.inputs["Base Color"]`（影响材质预览/渲染），同时设 `mat.diffuse_color`（影响默认 SOLID 实体视口）；只想让实体视口立刻看到颜色时两个都要设。
  - 枚举属性（如 `render.engine`、颜色空间、修改器类型）不要硬猜字符串；先读取 RNA 枚举项，例如 `bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items`（对象实例属性可在对应实例的 `bl_rna.properties[...]` 查 `enum_items`），或 `try/except` 打印合法值。
- **外部模型尺度**：导入模型后立刻打印 `obj.dimensions`、位置与包围盒，不要假定模型尺度是米或原点在地面。
- **渲染引擎**：视口离屏截图走当前视口 shading；`RENDERED`（Cycles 渐进渲染）模式在离屏截图下可能无画面，日常检查优先 `SOLID` / `MATERIAL` 预览，或用 `bpy.ops.render.render(write_still=True)` 渲染到文件后读取图片。
- **截图尺寸**：日常检查 `--max-size 800`~`1000` 省 token，需要看局部细节再调大（范围 `64..4096`）。

## 超时与长任务纪律（红线）

Blender 主线程一旦开始执行一段 Python，外部无法安全强杀它；超时只会断开等待中的连接，正在跑的任务仍会继续跑完。

当 `exec` 超时（退出码 `4`）或命令被用户中断：

1. **立刻不要重发同样的建模脚本**（极易重复建模、重复叠加修改器）。
2. 先跑 `blender-cli status`（它不会阻塞在业务锁上）：若显示 `busy`，看 `in_flight` 的 `running_for` 秒数，间隔 10~20 秒再查，直到不再 `busy`。
3. 不再 busy 后，用 `blender-cli scene --filter ...` 或一小段只读 `exec`（打印相关对象数量、位置）确认刚才的脚本执行到了哪一步，再决定补做剩余部分或回滚。

如需重置为空场景，先确认未保存改动已处理并得到用户同意，再运行：

```bash
blender-cli exec 'import bpy; bpy.ops.wm.read_homefile(use_empty=True); print("reset to empty scene")'
```

**严禁使用 `bpy.ops.wm.read_factory_settings()`**：它会重置偏好并卸载本插件、永久断开连接，插件也会主动拒绝这段代码。

## 排障速查表（按退出码）

| 退出码 | 含义 | 动作 |
|---|---|---|
| `0` | 成功（`status` 下 `busy` 也是 `0`） | 正常继续；检查 `status` 输出确认是否 busy |
| `1` | `exec` 脚本抛异常 | 看 stderr 的 `<blender-cli>` 行号与异常消息；若已部分执行，重写为幂等版本（按名字复用/先删后建）再重发修正版 |
| `2` | 参数/JSON/代码为空或 bridge `BAD_REQUEST` | 修正命令参数、文件路径或 `--params` JSON |
| `3` | Blender 不可达、socket 断流或插件返回命令错误 | 先 `blender-cli doctor` 看根因与插件 `last_error`，不要盲目重发建模代码 |
| `4` | 通信超时（bridge `UPSTREAM_TIMEOUT` 或 CLI httpx 超时） | **严禁直接重发代码**；循环 `blender-cli status` 等不再 busy 后查场景确认执行结果 |
| `5` | 连不上 bridge（未启动或项目 `.blender_cli/` 无状态文件） | 运行 `blender-cli up`；仍失败看 `blender-cli logs -n 50` 或 `doctor` |
| `6` | 未授权（token 不符）或 Origin 被拒 | 使用项目目录默认寻址（不要手传错 `--token`/`--url`）；必要时 `blender-cli down && blender-cli up` |
| `7` | `UPSTREAM_BUSY`（`no_wait` 被拒或等锁超时） | 另一个命令/session 正占用连接；`blender-cli status` 看 `in_flight`，稍后重试或错峰 |
| `8` | `up` 启动失败 | 看 `blender-cli logs -n 50`（日志在项目 `.blender_cli/` 下）；显式 `--port` 冲突可换 `--port 0` 或 `--name` |
| `9` | bridge 内部错误或收到异常响应 | `blender-cli logs -n 100` 查服务端堆栈 |

## 多实例并行

同一默认 bridge 连接到同一个 Blender 场景，多个 session 串行发命令仍可能在业务上互相覆盖。需要真正并行时，开多个 Blender GUI，各自在插件偏好里设不同端口（如 `19876`、`19877`），分别启动独立 bridge：

```bash
blender-cli up --name projA --blender-port 19876
blender-cli up --name projB --blender-port 19877
blender-cli --name projA exec 'import bpy; print(bpy.context.scene.name)'
# 或：blender-cli exec --name projB 'import bpy; print(bpy.context.scene.name)'
```

正常任务结束**不需要**执行 `blender-cli down`；bridge 空闲常驻即可复用。只有改了 server 代码或明确需要重启时才 `down`。

## 安全红线

- `exec` 等同于在当前桌面用户的 Blender 进程里执行任意 Python：**不是沙箱**。文件沙箱（如 bwrap）也约束不了已经跑在宿主上的 Blender GUI。
- 不读写与当前任务无关的私人文件，不读取 `~/.ssh`、密钥、token 文件，不擅自访问内网/外网敏感端点，不下载执行不可信脚本。
- 不擅自覆盖用户已有的 `.blend` 原文件：保存时另存为新文件或写到用户明确指定的路径；会丢弃未保存改动的操作先征得用户同意。
- 插件和 bridge 默认只监听本机回环地址（`127.0.0.1`），不要主动改为对局域网开放。
