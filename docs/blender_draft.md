# Blender CLI Bridge 实施规格书（独立新仓库 / GPLv3）

> 本文是**自包含实现规格书**。请把它放进一个全新的空仓库（例如 `docs/blender_draft.md` 或仓库根目录），交给执行 agent 从零实现；实现时**不需要**参考任何外部聊天记录或临时目录。
>
> 许可与代码来源约定：
> - 新仓库采用 **GPL-3.0-or-later**（与 GPLv3 完全兼容且便于上游生态对齐），根目录放 GPLv3 `LICENSE` 全文，源文件头标注 `# SPDX-License-Identifier: GPL-3.0-or-later`。
> - **不 vendor、不复制整文件、不 import、不依赖** `mcp-for-blender`（或旧的 `blender-mcp`）的任何代码与 Python 包，**不使用也不安装 `mcp` / FastMCP**（彻底绕开 MCP 协议、stdio 子进程与官方 SDK 依赖）。
> - 只借鉴 Blender 自动化领域的公开机制与经验（网络线程不碰 `bpy`、`bpy.app.timers` 主线程消费队列、`temp_override` 提供视口上下文、离屏 GPU 绘制避免后台窗口黑图等），代码全部在新仓库中干净编写。**零遥测、零使用统计、零自动版本检查联网、零内置推广链接、零云服务调用。**

---

## 1. 目标与总体架构

### 1.1 目标

让任意 coding agent 的会话（session）能够在本机驱动一个**正在运行 GUI 的 Blender** 执行建模/材质/灯光/动画/渲染预览等任务，通过极其简单稳定的命令行工具交互，不依赖任何 LLM 工具协议框架：

- 三层架构（严格按此实现）：

```text
Agent session（用 bash 执行 CLI 命令，用 tmux 管理常驻服务）
    │  ① 子进程命令：blender-cli <subcommand> ...
    ▼
blender-cli（一次性 CLI 客户端进程，HTTP 用 httpx）
    │  ② 本机 HTTP JSON：http://127.0.0.1:<bridge_port>/v1/...
    │     请求头：Authorization: Bearer <token>
    ▼
blender-cli-server（Flask 桥接服务，常驻进程；由 session 在 tmux 中启动/停止）
    │  ③ 本机 TCP 长连接池，NDJSON 协议（每行一个 JSON，带 id 关联）
    │     默认连 127.0.0.1:19876
    ▼
blender_cli_addon.py（自研 Blender 插件，运行在 Blender GUI 进程内）
    socket accept 线程 + 每连接读线程 → queue.Queue → bpy.app.timers 主线程消费 → 回写响应
```

### 1.2 三个组件的生命周期与职责

| 组件 | 谁启动 | 生命周期 | 职责 |
|---|---|---|---|
| **Blender GUI + 自研插件** | 用户正常打开 Blender（或用户明确同意后命令启动 `blender`） | 随 Blender 启动/退出；插件启用时自动监听 `127.0.0.1:19876`（可在插件偏好中改端口或关闭自启） | 在本机 TCP 端口接收 JSON 命令，在 **Blender 主线程**执行 `bpy` 代码、查询场景、截图保存 PNG，返回结果 |
| **`blender-cli-server`**（Flask） | **Agent session 通过 tmux 启动**（推荐直接执行 `blender-cli up` 一键幂等拉起 tmux，也可手敲 tmux 命令） | 常驻；`blender-cli down`（优雅 HTTP 关停 + 兜底 kill tmux）、`tmux kill-session` 或服务端信号退出；与 Blender **不是父子关系**，各自独立生死 | 维护到 Blender TCP socket 的长连接池、按连接串行加锁、记录正在执行的任务（in-flight）供非阻塞状态查询、超时后丢弃断流 socket、鉴权与参数/结果处理 |
| **`blender-cli`**（httpx） | 每次调用一次性运行，跑完即退出 | 毫秒~单次命令超时时长 | 提供子命令（`up/down/status/exec/scene/shot/info/logs` 等），通过 `httpx` 访问 bridge HTTP 接口，把输出和退出码干净地呈现给脚本和模型 |

### 1.3 核心设计原则（每条都对应真实坑，务必遵守）

1. **只用 httpx + Flask 两个外部 Python 依赖**：宿主机 Python 环境只需要 `flask` 和 `httpx`；Blender 插件只跑在 Blender 自带 Python 里，只用 Python 标准库 + Blender 内置模块（`bpy`、`gpu`、`numpy`）。**绝不**在 `pyproject.toml` 里声明 `numpy`（宿主环境不需要装它）。
2. **Blender 主线程不可抢占 → 用“观测”代替“假取消”**：Blender 正在执行一段长 Python（如大布尔运算、渲染、导入大模型）时，外部任何信号都无法安全中断它。因此系统必须提供**非阻塞的状态查询**（`blender-cli status` 在别的命令正在执行时也能立刻返回“正在忙，已执行 N 秒”，绝不排队等锁卡死），并规定超时后明确提示“Blender 中的操作可能仍在继续执行”。
3. **非幂等命令绝不自动重试**：`execute` 脚本可能已经建了一半物体再断线，如果客户端/桥自动重发会造成重复建模、重复修改。只有在请求字节**尚未发出**前发现需要新建连接才是安全首次发送；一旦已发出或正在等响应，失败/超时一律如实报错，让调用方先查场景再决定。
4. **图片走“共享文件路径”，不走大 base64**：插件把截图 PNG 直接写到指定文件路径并返回路径，bridge 和 CLI 只传这个路径（几行文本）。默认输出目录在**当前工作目录下的 `.blender_shots/`**（而不是宿主 `/tmp`），原因：某些 agent harness（如开启文件沙箱 bwrap 的环境）会把 session 私有 `tmp/` 挂载到 `/tmp`，写在宿主 `/tmp` 的文件在沙箱内可能读不到；写当前工作区目录在任何 harness 里都能看到。agent 拿到路径后用它自己的读图工具（如 `read`）查看图片。
5. **面向多 session 共享与隔离都能用**：
   - 默认所有 session 共享一个 `default` bridge 和同一个 Blender（`blender-cli up` 幂等，谁需要谁运行，已在跑就直接复用），底层由 bridge 上游锁与插件队列保证 TCP 层绝不串包。
   - 需要两个 session 并行操作互不干扰的不同 Blender 时，用户开两个 Blender GUI 实例并在插件偏好里设置不同端口（如 `19876`、`19877`），各 session 用 `blender-cli up --name projA --blender-port 19876` 和 `--name projB --blender-port 19877` 启动各自独立的 tmux bridge（非 default 的 `name` 默认用 OS 分配的随机空闲端口，靠状态文件分发真实端口，永不撞端口）。

---

## 2. 自研 Blender 插件（`blender_cli_addon.py`）

### 2.1 文件位置、运行环境与打包

- 仓库内路径：`src/blender_cli/addon_pkg/blender_cli_addon.py`（同目录放一个空的 `src/blender_cli/addon_pkg/__init__.py`，**唯一目的是让 setuptools 把包目录下的 `.py` 文件自动打进 wheel**，避免单独配置 package-data 时漏打包导致 `pip install` 后找不到插件文件；读取时用 `importlib.resources.files("blender_cli.addon_pkg").joinpath("blender_cli_addon.py")`）。
- 安装到 Blender 时，只把 **`blender_cli_addon.py` 这一个文件**复制到 Blender 用户 addons 目录（文件名固定 `blender_cli_addon.py`），因此它**绝不能 import 外层 `blender_cli` 包、不能 import Flask/httpx、不能 import `requests`**。
- 允许 import 的内容（全部来自 Python 标准库或 Blender 自带运行时）：`bpy`、`gpu`、`numpy`（Blender 内置自带），以及标准库 `socket`、`threading`、`queue`、`select`、`json`、`time`、`traceback`、`io`、`math`、`re`、`os`、`contextlib`、`ipaddress` 等。

### 2.2 `bl_info`、偏好设置与 UI 面板

- `bl_info`：
  ```python
  bl_info = {
      "name": "Blender CLI Bridge",
      "author": "<项目名>",
      "version": (0, 1, 0),
      "blender": (4, 0, 0),
      "location": "View3D > Sidebar > Blender CLI",
      "description": "Local TCP bridge for executing Blender Python via blender-cli",
      "category": "Interface",
  }
  ```
- AddonPreferences（`bl_idname = __name__`；代码里所有偏好查找统一用 `bpy.context.preferences.addons.get(__name__)` 或 `context.preferences.addons.get(__name__)`，保证无论文件放哪模块名都对得上）：
  - `port: IntProperty(name="Port", default=19876, min=1024, max=65535)`（**刻意选 `19876` 而不是 `9876`**，避免与可能已安装的上游 `mcp-for-blender` 插件抢端口）。
  - `auto_start: BoolProperty(name="Auto-start on Blender load", default=True)`。
  - 说明文案：`bind_address` 固定为 loopback（见下），非高级需求不用做成偏好项；也可以提供 `bind_address` 字符串默认 `"127.0.0.1"` 但在启动前强制校验 loopback。
- 安全强制规则：**只允许绑定 loopback 地址**。启动时用 `ipaddress.ip_address(bind_address).is_loopback` 校验（`"localhost"` 映射为 `"127.0.0.1"`），如果不是 loopback（例如 `0.0.0.0` 或局域网 IP），直接拒绝启动并在控制台/面板打印明确原因（因为本插件执行的是无鉴权本机 socket 命令，暴露到网络等于给局域网开任意 Python 执行后门）。
- 3D 视口侧边栏面板 `bpy.types.Panel`（`bl_space_type = 'VIEW_3D'`、`bl_region_type = 'UI'`、`bl_category = 'Blender CLI'`）：
  - 显示当前 server 运行状态（running / stopped）、监听地址端口、最近一条错误（如有）。
  - 两个按钮：Start Server、Stop Server（`bpy.types.Operator`，`bl_idname` 如 `"blender_cli.start_server"` / `"blender_cli.stop_server"`）。
  - 两行简短静态说明：提示通过 `blender-cli` 命令行工具连接；展示当前偏好端口。
  - 不含任何账号/API Key 输入框、推广按钮、遥测复选框或更新按钮。

### 2.3 启动、停止与自动恢复

- 插件内部保存一个模块级 server 实例引用（如 `sys.modules[__name__]` 属性或模块全局变量 `_server`）以及 `_user_stopped` 标志：
  - 用户手动点 Stop 时置 `_user_stopped = True`；手动点 Start 时清回 `False`。
  - `start()`：
    - 若 `bpy.app.background` 为 `True`：**拒绝启动**，打印 `Blender CLI Bridge: background mode (blender -b) is not supported because timers do not run reliably without a GUI loop. Run Blender with a GUI (or xvfb-run -a blender).` 并返回。原因：`bpy.app.timers` 在无窗口后台模式下不会稳定驱动，会出现“端口在监听但命令永远不执行”的假死。
    - 若已在运行，直接返回。
    - 创建 `socket.socket(AF_INET, SOCK_STREAM)`，`setsockopt(SOL_SOCKET, SO_REUSEADDR, 1)`，`bind((host, port))`，`listen(16)`，`settimeout(1.0)`。
    - 启动 daemon accept 线程 `_accept_loop(listening_socket)`。
    - 在**主线程**（`start()` 的调用方必须是主线程的 Operator 或 timer 回调）调用 `bpy.app.timers.register(self._drain_timer, persistent=True)`。
    - 若 bind 失败（如端口被占），关闭 socket、清理状态并打印一次清楚的错误（**不抛出异常打断 Blender 启动流程**）。
  - `stop()`：
    - `self.running = False`；注销 `_drain_timer`（若仍注册）；关闭监听 socket；对所有已连接 client socket 调 `shutdown(socket.SHUT_RDWR)`（忽略 OSError）并 `close()`（防止读线程永远卡在 `recv`）；清空 `command_queue`（不断清理直到 `queue.Empty`）；清空 `_dead_clients` / 客户端登记表。
  - `register()`：
    - 注册 Preferences、Operators、Panel。
    - 注册 `load_post` handler（装饰 `@persistent`）：文件加载完成后安排一次延迟 0.5s 的 `bpy.app.timers.register(_ensure_started_once, first_interval=0.5)`，在回调里检查 `auto_start`、非 `_user_stopped`、当前 server 状态（若 `server.running` 但监听线程已死或 drain timer 不在，先 `stop()` 再 `start()`；若偏好端口与运行端口不同则重绑），确保加载新 `.blend` 后桥仍然可用且不会因 `load_post` 重入重复注册多个 timer。
    - 初次 `register()` 也排一个 0.5s 延迟启动 timer（等 Blender 窗口和场景上下文初始化完成再 bind）。
  - `unregister()`：注销 timer、`load_post` handler，调用 `stop()`，再注销 Blender 类。

### 2.4 线程模型（核心：任何非主线程绝不碰 `bpy`）

用“网络线程收发包 + 主线程 timer 执行”模型：

- 状态字段：
  - `command_queue: queue.Queue`（元素 `(request_dict, client_socket)`）
  - `_clients: set[socket.socket]`、`_dead_clients: set[socket.socket]`、`_clients_lock: threading.Lock`（保护两个集合的增删查）
  - `_write_locks: dict[socket.socket, threading.Lock]`（或每个 client 包装成小对象 `ClientConn(sock, write_lock)` 放在注册表里，更整洁）
- **accept 线程 `_accept_loop`**：循环 `while self.running and self.socket is listener:`，`listener.accept()`（`socket.timeout` 继续下一轮），每来一个连接建一个轻量 `ClientConn` 登记进 `_clients`，起一个 daemon 线程跑 `_client_reader(conn)`。
- **每连接读线程 `_client_reader(conn)`**（只做纯字节/JSON 工作，绝不调用 `bpy`）：
  - 用 `reader = conn.sock.makefile("rb")` 循环 `line = reader.readline(MAX_REQUEST_LINE_BYTES + 1)`（`MAX_REQUEST_LINE_BYTES = 16 * 1024 * 1024`，16MB 足以容纳很大的建模脚本）。
  - 若 `line == b""`（对端 EOF）或 socket 异常/OSError → 从 `_clients` 移除并加入 `_dead_clients`、关闭 socket 和 reader、退出线程。
  - 若 `len(line) > MAX_REQUEST_LINE_BYTES` 且不以 `b"\n"` 结尾 → 向该 client 发送一条 `{"id": None, "ok": false, "error": {"code": "REQUEST_TOO_LARGE", "message": ...}}`，然后关闭该连接退出线程（防无限无换行字节流撑爆内存）。
  - 若行只有空白字符 → 忽略。
  - `json.loads(line.decode("utf-8"))` 失败或非 dict → 给该 client 回一条协议错误响应（`id` 取不到就为 `None`，`code="INVALID_JSON"`），**继续读下一行**（不断开，容错性更好）。
  - 校验基本结构：必须是 dict、有非空字符串 `type`、可选 `id`（要求 `id` 必填为 `str` 或 `int`；缺 `id` 直接回 `INVALID_REQUEST` 错误）、可选 `params` 必须是 dict（缺省 `{}`）。结构不合法 → 回 `INVALID_REQUEST` 错误并继续下一行。
  - 合法请求 → `self.command_queue.put((req, conn))`。
- **主线程 `_drain_timer`**（每 50ms 被 `bpy.app.timers` 调用一次）：
  - 若 `not self.running`：返回 `None`（让 Blender 自动注销此 timer）。
  - 循环从 `command_queue.get_nowait()` 取任务直到 `queue.Empty`（每轮先检查 `self.running`）：
    1. 先检查 `_dead_clients` 是否包含 `conn`（在 `_clients_lock` 内检查）：**若客户端在排队等待期间已经断开，直接跳过这条命令、绝不执行！**（纯内存集合判断，**不要用 `MSG_PEEK` 去 `recv` 探测**，因为读线程也在 `recv` 同一个 socket，双线程同时读会抢字节引发竞态——这是干净实现优于常见写法的地方。）
    2. 调用 `result_envelope = self.execute_command(req)`（见 2.6），外层必须包 `try ... except BaseException as e:`：任何意外都转成 `{"id": req.get("id"), "ok": false, "error": {"code": "INTERNAL_ERROR", "message": str(e), "traceback": traceback.format_exc()}}`。
    3. 序列化 `data = (json.dumps(result_envelope, ensure_ascii=False) + "\n").encode("utf-8")`（若序列化结果含不可 JSON 序列化对象抛 `TypeError`，兜底把结果转 `repr` 或降级为错误响应，**保证这一条命令必定有响应发出**，绝不让响应丢失导致 bridge 等超时）。
    4. 用 `conn.write_lock` 包住 `conn.sock.sendall(data)`；若发送抛 `OSError` → 标记 `_dead_clients`、关闭该 socket（**绝不在失败响应上抛异常跳出 timer**）。
  - **最外层兜底原则（极重要）**：`_drain_timer` 整体任何路径都**绝不能有异常逃逸出去**。在 Blender 中，timer 回调一旦抛出未捕获异常，Blender 会**永久注销该 timer**，此后端口还能 accept 但队列再无人消费，整个桥假死。必须在最外层再套一层 `try...except BaseException:`，捕获后打印 traceback 并返回 `0.05` 继续存活。
  - 返回 `0.05`（秒，即 20Hz 轮询间隔）。

### 2.5 自定义 TCP 协议（NDJSON，带 `id` 关联）

我们自研插件与本桥私有使用，不兼容也不需要兼容任何外部协议。

- 帧格式：每条消息为 **UTF-8 编码的单个 JSON 对象 + 一个换行符 `\n`**（`json.dumps(..., ensure_ascii=False)` 会把字符串内部换行转义为字面 `\n`，因此物理上永远只占一行）。
- 读侧统一按 `\n` 切分（读线程 `makefile("rb").readline(...)`；bridge 侧客户端用 `sock.recv` 累积进 `bytearray` 找 `\n`，见 3.3）。写侧全部使用 `sendall` 并配每连接 `write_lock`（插件端由主线程写所有响应，天然串行，加上锁更稳）。
- 请求：
  ```json
  {"id": "r-9f2a...", "type": "execute", "params": {"code": "print(1+1)\n"}}
  ```
- 响应信封（协议/通道层）：
  - 成功处理：`{"id": "r-9f2a...", "ok": true, "result": { ... }}`
  - 通道/协议/未知命令/内部异常失败：`{"id": "r-9f2a...", "ok": false, "error": {"code": "...", "message": "...", "traceback": "..."}}`
  - 语义区分（定死，避免两套错误混淆）：
    - 信封的 `ok` 表示**插件是否正确接收并分发了这条命令**（未知命令类型、参数校验失败属于 `ok: false`，`error.code` 如 `UNKNOWN_COMMAND` / `INVALID_PARAMS`）。
    - 对 `execute` 而言，Python 脚本正常跑完流程但业务抛了异常（如建模脚本里 `KeyError`），属于 `ok: true` 的响应，**脚本执行成败放在 `result.success`（bool）里**；`result` 结构见下。这样 bridge 层不需要理解脚本错误细节，直接把 `result` 透传给 CLI，由 CLI 根据 `result.success` 决定退出码 `0` 还是 `1`。

### 2.6 支持的 5 个命令类型与精确语义

#### 1. `ping`
- `params`: `{}`
- `result`: `{"pong": true, "timestamp": time.time()}`
- 不读取/修改场景，最快路径。

#### 2. `info`
- `params`: `{}`
- `result`（全部 JSON 原生类型，str/int/float/list/dict）：
  - `addon_version`（字符串，如 `"0.1.0"`）
  - `protocol_version`（整数 `1`）
  - `blender_version`（`bpy.app.version_string`）
  - `scene_name`（`bpy.context.scene.name`）
  - `blend_filepath`（`bpy.data.filepath`，未保存过为空串 `""`）
  - `frame_current`（`int(bpy.context.scene.frame_current)`）

#### 3. `scene`（结构化场景摘要）
- `params`: `limit`（int，默认 `50`，钳制到 `1..500`）、`name_contains`（str，默认 `""`，大小写不敏感子串过滤对象名）
- `result`:
  - `name`: 场景名
  - `frame`: 当前帧
  - `object_count`: `len(scene.objects)`
  - `materials_count`: `len(bpy.data.materials)`
  - `collection_names`: 顶层集合名称列表（最多 100 个）
  - `objects`: 过滤后前 `limit` 个对象的列表，每项包含：
    - `name`（str）、`type`（str，如 `MESH`/`CAMERA`/`LIGHT`/`EMPTY`）
    - `location`: `[round(float(x), 4) for x in obj.location]`
    - `dimensions`: `[round(float(x), 4) for x in obj.dimensions]`（世界尺寸，模型判断大小最直观）
    - `visible`: `bool(obj.visible_get())`
    - `materials`: 非空材质槽名称列表（最多前 8 个）
  - `returned`: 实际返回条数（int），`total_matching`: 满足 `name_contains` 的总对象数（int，让模型知道有没有因 `limit` 截断）
- 全部转 Python 原生 `float`/`int`/`str`/`bool`（**不要直接放 `Vector`/`Matrix`/`bpy.types.*` 对象**，否则 `json.dumps` 会失败）。

#### 4. `execute`（核心：在 Blender 主线程执行 Python）
- `params`: `code`（必填非空 str）
- 执行前保护检查：
  - 拒绝包含 `read_factory_settings` 的代码（用正则 `r"\bread_factory_settings\b"`）：调用它会重置用户偏好并禁用本插件，导致桥连接永久断开。返回 `result.success = False`，错误 message 里明确指引：**“如需清空场景重新开始，请使用 `bpy.ops.wm.read_homefile(use_empty=True)`（会丢弃未保存改动，执行前确认已保存或用户同意）。”**
- 执行环境：
  - `namespace = {"__name__": "__blender_cli__", "bpy": bpy, "mathutils": mathutils}`（每次 `execute` 都是全新 namespace，脚本不依赖上一次的全局变量残留，状态都放 Blender 场景数据里——稳定可预期）。
  - 视口上下文 override：写一个小 `@contextlib.contextmanager` 辅助函数 `_view3d_context()`，用 `contextlib.ExitStack()` + `contextlib.suppress(Exception)` 尝试组装 `override` dict：
    - `window`：`bpy.context.window` 或 `bpy.context.window_manager.windows[0]`（有 `windows` 时）；
    - `area`：该 window 的 `screen.areas` 中第一个 `area.type == "VIEW_3D"` 的 area；
    - `region`：该 `area.regions` 中第一个 `region.type == "WINDOW"` 的 region。
    - 只有非空的 key 放进 `override`；若 `override` 非空且 `bpy.context` 有 `temp_override`，用 `ExitStack` enter `bpy.context.temp_override(**override)`，否则直接 yield。目的：在 timer 回调里 `bpy.context` 默认没有 window/area/region，导致 `bpy.ops.mesh.primitive_cube_add` 等操作符的 `poll` 失败或 `bpy.context.object` 不对；补上视口上下文后就像用户在 3D 视口里运行脚本一样正常。
  - 用 `io.StringIO()` 分别建 `out_buf`、`err_buf`，在 `contextlib.redirect_stdout(out_buf)` 和 `contextlib.redirect_stderr(err_buf)` 与 `_view3d_context()` 的嵌套 `with` 中执行：
    ```python
    code_obj = compile(code, "<blender-cli>", "exec")
    exec(code_obj, namespace)
    ```
    （显式 `compile(..., "<blender-cli>", "exec")` 让报错 traceback 显示 `<blender-cli>` 第 N 行，行号与用户提交的脚本行号一一对应。）
- `result` 返回结构（永远返回该结构，脚本异常时也是 `ok: true` + 此 `result`）：
  - 成功：`{"success": true, "stdout": out_buf.getvalue(), "stderr": err_buf.getvalue(), "exception": None}`
  - 失败（`except BaseException as e:` 捕获，含 `SystemExit`）：
    - `exception_type = type(e).__name__`；`message = str(e)`
    - 若 `isinstance(e, SystemExit)`：`message = f"Script called sys.exit({e.code}); execution stopped, Blender is still running."`
    - `traceback_text = traceback.format_exc()`
    - `{"success": false, "stdout": out_buf.getvalue(), "stderr": err_buf.getvalue(), "exception": {"type": exception_type, "message": message, "traceback": traceback_text}}`
    - **注意 `stdout` 和 `stderr` 一定要保留脚本崩溃前已经 `print` 出来的内容并返回给调用方**（这对模型定位“第几步开始出错”非常关键）。

#### 5. `screenshot`（视口截图保存为 PNG 文件）
- `params`: `filepath`（必填 str，`.png` 后缀的绝对路径；插件侧 `os.path.abspath` 规范化并 `os.makedirs(dirname, exist_ok=True)`）、`max_size`（int，默认 `1000`，钳制 `64..4096`，最长边像素上限）
- 为什么用离屏绘制：直接截 OS 窗口（`bpy.ops.screen.screenshot_area`）抓的是窗口系统 framebuffer，**当 Blender 窗口不在前台或未被桌面合成器合成时画面是全黑的**。离屏 GPU 绘制（`gpu.types.GPUOffScreen`）直接在 GPU 上按 3D 视口视角绘制，不依赖窗口是否前台可见。
- 实现算法（使用 Blender 标准公开 `gpu` API）：
  1. 在当前 `bpy.context.screen`（若无则回退到 `bpy.context.window_manager.windows[0].screen`）找第一个 `type == 'VIEW_3D'` 的 `area`，取 `space = area.spaces.active`、`region`（`type == 'WINDOW'`）、`r3d = space.region_3d`；任一找不到或 `r3d is None` 时走下面的回退路径或直接返回明确错误（优先尝试回退路径）。
  2. 计算 `width, height`：`src_w, src_h = region.width, region.height`，若 `max(src_w, src_h) > max_size`，按比例 `s = max_size / max(src_w, src_h)` 得 `width = max(1, int(src_w * s))`、`height = max(1, int(src_h * s))`（保持长宽比）。
  3. 离屏路径 `method = "offscreen"`：
     - `offscreen = gpu.types.GPUOffScreen(width, height)`（函数内 `import gpu`、`import numpy as np`）
     - `try:` 调用 `offscreen.draw_view3d(bpy.context.scene, bpy.context.view_layer, space, region, r3d.view_matrix, r3d.window_matrix, do_color_management=True)`，随后 `buf = offscreen.texture_color.read()`；`finally: offscreen.free()`。
     - 设置 `buf.dimensions = width * height * 4`；`pixels = np.asarray(buf, dtype=np.float32) / 255.0`（GPU 读出的 0..255 缓冲转成 0..1 float 像素，每像素 4 通道 RGBA）。
     - 建临时图像：`image = bpy.data.images.new("blender_cli_tmp_shot", width, height, alpha=True)`，**用 `try...finally` 包住**，确保 `finally:` 一定执行 `bpy.data.images.remove(image)`（防每次截图都在 `.blend` 数据里残留一个临时图像块、日积月累污染用户文件！）。
     - 在 `try` 内执行：`image.pixels.foreach_set(pixels.ravel())`；`image.filepath_raw = filepath`；`image.file_format = "PNG"`；`image.save()`。
  4. 回退路径 `method = "window_grab"`（仅当上面离屏路径抛异常时进入）：用 `bpy.context.temp_override` 带 `window/area/region` 调用 `bpy.ops.screen.screenshot_area(filepath=filepath)`（如需要缩放，可用 `bpy.data.images.load(filepath)` 读回、`img.scale(...)`、`img.save()` 后再移除临时 `img` datablock）。
  5. `result`: `{"filepath": os.path.abspath(filepath), "width": width, "height": height, "method": method, "scene": bpy.context.scene.name}`。
- 说明：若保存路径所在磁盘不可写或离屏与回退都失败，`execute_command` 捕获后返回 `ok: false` + `error`（`code="SCREENSHOT_FAILED"`，含原因与 traceback），不崩溃 timer。

### 2.7 插件语法自检与无 Blender 测试边界

- 在普通宿主 Python 环境中 `blender_cli_addon.py` 无法 import（没有 `bpy`），测试时**不要直接 import 它执行**，只做 `compile(source_text, filename, "exec")` / `ast.parse` 语法与 AST 级检查（例如断言不存在任何 `requests`/`mcp`/`urllib.request`/`http.client` 网络客户端 import、不存在 `subprocess` 启动联网命令），真实功能放到有 Blender 的环境人工验收。

---

## 3. Flask 桥接服务（`blender-cli-server`）

### 3.1 运行模型（重要：单进程多线程，不要开多 worker）

- 使用 `app.run(host=host, port=port, threaded=True, debug=False, use_reloader=False)`（Werkzeug 自带 threaded server）。
- **严禁 `debug=True` 或 `use_reloader=True`**：reloader 会额外 fork 子进程，造成双实例、上游连接分裂、tmux 退出行为怪异。
- **不要套 gunicorn 多 worker**（也不要在文档推荐用户这么干）：多进程 worker 会把上游 TCP 连接池和“正在执行哪条命令”的状态拆散到不同进程，串行锁失效、状态查询失真。**单进程 + 多线程 + 进程内连接锁**正是本场景最简单且唯一正确的并发模型。

### 3.2 启动参数、状态文件与鉴权

- `server.py` argparse 参数：
  - `--host`（默认 `"127.0.0.1"`；非 loopback 必须显式 `--allow-remote` 才允许）
  - `--port`（int，默认 `18976`；传 `0` 由操作系统分配空闲端口）
  - `--name`（默认 `"default"`；只允许 `[A-Za-z0-9_-]{1,40}`，非法直接退出码 2）
  - `--blender-host`（默认 `"127.0.0.1"`）、`--blender-port`（int，默认 `19876`）
  - `--token`（默认读取环境变量 `BLENDER_BRIDGE_TOKEN`，仍为空时启动时生成 `secrets.token_urlsafe(32)`）
  - `--default-timeout`（float，默认 `120.0` 秒，单次请求未指定 timeout 时的默认值）
  - `--max-timeout`（float，默认 `600.0` 秒，单次请求 timeout 允许的最大值）
  - `--log-file`（可选；server 自身的结构化日志除 stderr 外也可写入该文件，方便 `up` 收集）

- **状态文件（用于把实际端口和 token 交给 CLI，避免端口冲突与密钥明文写死在配置里）**：
  - 目录：`Path(os.environ.get("XDG_RUNTIME_DIR") or "/tmp") / "blender-cli"`，`mkdir(parents=True, exist_ok=True)`，并 `os.chmod(dir, 0o700)`（尽力而为，忽略不支持 chmod 的平台异常）。
  - 路径：`<dir>/<name>.json`。
  - 内容：`{"name", "url": f"http://127.0.0.1:{bound_port}", "host", "port": bound_port（app.run 前若 port=0，可预先 socket bind 127.0.0.1:0 取 getsockname 端口号、关闭后立即交给 Flask 使用，或直接在状态文件里写预分配端口）, "pid": os.getpid(), "token", "blender_host", "blender_port", "started_at": time.time()}`。
  - 写入方式：先写同目录临时文件 `<name>.json.<pid>.tmp` → `os.chmod(tmp, 0o600)` → `os.replace(tmp, final)`（保证任何时刻状态文件要么完整旧版本要么完整新版本，权限始终 0600）。`port=0` 时预分配端口的小竞争可接受；或选择默认固定端口 `18976` 时无此问题（`up` 对 default name 默认传固定 `18976`）。
  - 清理：正常关闭（收到 `/v1/shutdown`、SIGINT、SIGTERM）时先关闭连接池所有 socket，再读状态文件，**仅当文件里记录的 `pid` 等于当前 `os.getpid()` 时才 `unlink`**（防止旧进程退出时把刚启动的新实例的状态文件删了）。

- **HTTP 鉴权与防网页跨站调用**：
  - `GET /healthz` 不要求 token，返回 `{"ok": true, "service": "blender-cli-server", "name": name, "version": __version__}`（不含 token、不触碰上游 socket，永不阻塞）。
  - 其余 `/v1/*` 所有请求：
    1. 检查 `Origin` 头：若存在且 hostname 不是 `127.0.0.1` 或 `localhost` → 返回 `403` `FORBIDDEN`（防 DNS rebinding）。
    2. 检查 `Authorization` 头是否等于 `f"Bearer {token}"`，用 `hmac.compare_digest` 常量时间比较；不符返回 `401` `{"ok": false, "error": {"code": "UNAUTHORIZED", "message": "Invalid or missing bearer token."}}`。
    - 不开启 CORS（不加 `Access-Control-Allow-Origin`），浏览器跨源 JS 无法带自定义 `Authorization` 头通过预检，配合 token 与 Origin 校验可防网页恶意调用。

### 3.3 上游 TCP 客户端与连接池（`upstream.py`）

- 数据结构：
  - `UpstreamPool(default_blender=(host, port), default_timeout=120.0, max_timeout=600.0)`：
    - `_conns: dict[tuple[str, int], UpstreamConnection]` + `_pool_lock: threading.Lock`（按 `(blender_host, blender_port)` 维度缓存上游连接；请求可选传不同 `blender_host`/`blender_port` 覆盖默认目标，从而一个 bridge 也能按需连多个 Blender 端口）。
    - 方法：`execute_command(cmd_type, params, timeout=None, no_wait=False, blender_host=None, blender_port=None) -> dict`（返回 addon 响应信封的 `result` 部分并附带耗时；失败抛自定义异常子类）、`snapshot_status(probe=False, timeout=2.0) -> dict`、`close_all()`。
  - `UpstreamConnection`：
    - `addr: tuple[str, int]`、`sock: socket.socket | None`、`lock: threading.Lock`（保护整条“发送请求→接收完整响应”临界区）
    - `_recv_buf: bytearray`（该连接未消费完的字节流缓冲区）
    - `in_flight: dict | None`（`{"request_id", "type", "started_at"}`）、`command_count: int = 0`、`last_error: str = ""`

- `UpstreamConnection.send_command(cmd_type, params, timeout, no_wait)` 精确步骤：
  1. `deadline = time.monotonic() + timeout`。
  2. 获取锁：`acquired = self.lock.acquire(blocking=not no_wait, timeout=(max(0.0, deadline - time.monotonic()) if not no_wait else -1))`（注意 `threading.Lock.acquire(timeout=-1)` 在 `blocking=False` 时不能传非默认参数的兼容性写法：用 `if no_wait: acquired = self.lock.acquire(blocking=False)` 分支写，避免 `ValueError: can't specify a timeout for a non-blocking acquire`！）。
     - 若 `not acquired`：抛 `UpstreamBusyError`（携带当前 `self.in_flight` 摘要，映射 HTTP `409` `UPSTREAM_BUSY`）。
  3. 进入 `try: ... finally: self.lock.release()`：
     - 若 `self.sock is None`：调 `_open_socket()`（`socket.create_connection(self.addr, timeout=min(3.0, max(0.05, deadline - time.monotonic())))`，成功后 `setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)`）。若连接失败 → 抛 `BlenderUnreachableError`（映射 HTTP `502` `BLENDER_UNREACHABLE`，附可操作 hint）。此时请求尚未发送任何字节，不存在“重复执行”风险。
     - 设当前 `in_flight`：`{"request_id": req_id, "type": cmd_type, "started_at": time.time()}`，生成 `req_id = uuid.uuid4().hex[:12]`，请求对象 `{"id": req_id, "type": cmd_type, "params": params}`，序列化为 `payload = (json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8")`。
     - 发送 `self.sock.sendall(payload)`（`sendall` 前把 `sock.settimeout(剩余秒数)`）。
     - 循环读响应行（用 `self.sock.recv(65536)` 读块追加到 `self._recv_buf`）：
       - 每轮先找 `self._recv_buf.find(b"\n")`：找到则切出该行（并从 `_recv_buf` 移除该行和 `\n`），`json.loads` 解析。
       - 未找到换行：若 `len(self._recv_buf) > MAX_RESPONSE_LINE_BYTES`（设 `64 * 1024 * 1024` = 64MB）→ 抛协议错误（关闭连接）；检查剩余预算 `remaining = deadline - time.monotonic()`，`remaining <= 0` → 抛 `UpstreamTimeoutError`；否则 `self.sock.settimeout(min(remaining, 5.0))`（分段短 timeout 方便及时响应取消/检查剩余预算）后 `recv`；若 `recv` 返回 `b""`（EOF）→ 抛 `UpstreamBrokenError("Blender socket closed connection before response")`。
       - 校验收到 dict、`resp.get("id") == req_id`：若不匹配，说明协议流错乱 → 立即关闭并置空 `self.sock`、清空 `_recv_buf`，抛 `UpstreamProtocolError`（**绝不拿别人的响应冒充当前请求的响应**）。
       - `command_count += 1`；若 `resp.get("ok")` 为 `False` → 把 addon 返回的错误封装为 `AddonCommandError(code, message, hint)` 抛出（映射 HTTP `502` 或 `400`——统一映射 HTTP `502` `ADDON_ERROR` 但保留 addon 的原始 `code`/`message` 给 CLI 展示也可；更友好的是 HTTP `422` 或 `502` 均可，只要 CLI 退出码表一致。为简单一致，规定 addon `ok:false` 映射 HTTP `502`、`body["code"]` 用 `"ADDON_" + upstream_code` 或直接 `error` 里保留 `upstream_code`）；`ok` 为 `True` → 返回 `resp["result"]`。
     - **超时/连接中断统一清理**：捕获 `socket.timeout`（转成 `UpstreamTimeoutError`）和 `OSError`/协议错误（`UpstreamBrokenError` / `UpstreamProtocolError`）时，**一律调用 `self._drop_connection()`**（`try: self.sock.shutdown(socket.SHUT_RDWR)` 忽略异常 → `close()` → `self.sock = None` → `self._recv_buf.clear()`）。
       - 为什么必须丢弃整条 socket：协议按一问一答在 socket 上配对，超时/出错后旧响应可能晚点到，如果继续复用同一条 socket 就会污染下一次请求；关闭 socket 后插件端 `_client_reader` 检测到 EOF 会把连接标记为 `_dead_clients`，主线程 timer 还会**自动跳过该客户端尚未开始执行的排队命令**，一举两得。
       - **绝不自动重新连接重发这条已发出的命令**：超时和断线错误直接向上抛给 HTTP 层，在错误 `hint` 中写明：“请求已发出或已执行，Blender 中的操作可能仍在进行或已完成一部分。请先用 `blender-cli status` 查看是否仍在 busy，并查询场景状态后再决定是否重试，切勿盲目重复执行建模代码。”
     - `finally`（内层）清理 `self.in_flight = None`（无论成功失败都清空），外层释放 `self.lock`。

- `snapshot_status(probe: bool)` 的非阻塞设计（**严禁与在途命令抢锁卡死**）：
  - 遍历当前已知连接池里的连接（以及默认目标 `(blender_host, blender_port)`，即使还没建过连接也列出来）：
    - 尝试 `conn.lock.acquire(blocking=False)`：
      - 若**拿不到锁** → 直接记录 `{"host", "port", "state": "busy", "connected": conn.sock is not None, "in_flight": {..., "elapsed_sec": round(time.time() - started_at, 1)}}`（不读 socket、不发 ping），继续下一个。
      - 若拿到锁 → `try...finally: conn.lock.release()`：记录 `connected: conn.sock is not None`、`in_flight: None`；若 `probe=True` 且当前 `state` 不是 error，尝试用短超时（最多 `1.5s`）发一次 `ping` 确认 Blender addon 真实在线，返回 `probe: "ok"` 或记录失败原因（状态 `unreachable`）；若还没连接过且 `probe=False`，状态标 `"unknown"`（未探测）。同时把 `probe` 成功时拿到的 `info`（`blender_version`、`scene_name` 等缓存信息，存在连接对象上，首次连接或 `info` 命令后更新）一并返回。

### 3.4 HTTP 路由、请求/响应格式与状态码映射

统一响应约定：
- bridge 层成功收到上游结果：`HTTP 200`，body `{"ok": true, "result": <上游 result>, "elapsed_ms": <int>}`（`elapsed_ms` 放在顶层；对于 `exec`，`result` 内就是插件返回的 `{"success", "stdout", "stderr", "exception"}`）。
- bridge 层失败：`{"ok": false, "error": {"code": "<BRIDGE_CODE>", "message": "<人类可读原因>", "hint": "<可选：下一步该怎么办的具体操作建议>"}}`（外加可选 `"in_flight"` 字段在 `UPSTREAM_BUSY` 时方便判断）。

路由表：

| 方法与路径 | 鉴权 | 请求体 / 参数 | 行为与返回 |
|---|---|---|---|
| `GET /healthz` | 不需要 token | 无 | 立即返回 `{"ok": true, "service": "blender-cli-server", "name": ..., "version": ...}` |
| `GET /v1/status` | Bearer | query `?probe=1`（默认 `1`） | 调用非阻塞 `pool.snapshot_status(probe=...)`，返回 `{"ok": true, "bridge": {"name", "pid", "started_at", "blender_host", "blender_port"}, "upstreams": [ ... ]}`（upstreams 每项含 `host`, `port`, `state`（`ready`/`busy`/`unreachable`/`idle`）, `connected`, `busy`, `in_flight`（含 `elapsed_sec`）, `blender_version`（已知时）, `scene_name`（已知时）, `command_count`）。`/v1/status` 本身**永不因为 Blender 正在跑长任务而超时** |
| `POST /v1/exec` | Bearer | `{"code": "<非空字符串>", "timeout": 120, "max_output_chars": 20000, "no_wait": false, "blender_host": 可选, "blender_port": 可选}` | 调上游 `execute`；对返回 `result` 里的 `stdout`、`stderr`、`exception.traceback`（若存在）分别按 `max_output_chars`（默认 `20000`，钳制 `100..200000`）截断：超长保留前 N 字符并追加 `\n...[truncated: {total} chars total]`，并在返回 `result` 上标 `"truncated": true`。HTTP 始终 `200`（只要通道正常，无论脚本成败） |
| `POST /v1/scene` | Bearer | `{"limit": 50, "name_contains": "", "timeout": 15}` | 调上游 `scene`，透传 `result`（可对 `objects` 总量由 `limit` 控制，无需字符截断或简单保护上限） |
| `POST /v1/screenshot` | Bearer | `{"filepath": "<绝对路径.png>", "max_size": 1000, "timeout": 30}` | 校验 `filepath` 非空且后缀为 `.png`（大小写不敏感），传给上游 `screenshot`（bridge 侧 `Path(filepath).expanduser().resolve()` 转绝对路径再传，要求调用方传绝对路径更明确——直接 bridge 侧转绝对路径即可），透传 `result` |
| `POST /v1/command` | Bearer | `{"type": "<命令类型>", "params": {...}, "timeout": 30}` | 通用透传口子（`type` 需匹配 `^[a-z_]{1,40}$`），调上游对应命令，便于以后扩展插件新命令而不必改 bridge/CLI；`execute` 也可走此口子但推荐显式 `/v1/exec` |
| `POST /v1/shutdown` | Bearer | 可选空 JSON | 立即先返回 `200 {"ok": true, "shutting_down": true}`，启动一个 `threading.Timer(0.25, _delayed_exit)` 守护线程：调用 `pool.close_all()`、清理状态文件（仅自己 pid），然后 `os._exit(0)`（Werkzeug dev server 在 Flask 视图里直接 shutdown 最可靠的就是延时后 `os._exit(0)`，先让 HTTP 响应完整发回给客户端） |

错误映射表（bridge HTTP 状态码 + `error.code` + CLI 对应退出码）：

| 错误类型（`upstream.py` 异常） | HTTP 状态 | `error.code` | `blender-cli` 退出码 |
|---|---|---|---|
| 脚本执行抛异常（上游 `result.success == false`，属正常 `ok:true` 返回） | `200` | （在 `result.exception`） | `1` |
| 请求 JSON 解析失败 / 缺 `code` / 字段类型错 / `name` 非法 | `400` | `BAD_REQUEST` | `2` |
| 未授权 token / 非法 Origin | `401` / `403` | `UNAUTHORIZED` / `FORBIDDEN` | `6` |
| 连不上 Blender（`ConnectionRefusedError` 等连接阶段失败） | `502` | `BLENDER_UNREACHABLE` | `3` |
| Blender socket 中断 / 协议错误 / addon 信封 `ok:false` | `502` | `UPSTREAM_BROKEN` 或 `ADDON_ERROR`（细节放 `message`/`upstream_code`） | `3` |
| 与 Blender 通信超时（上游 socket 读超时） | `504` | `UPSTREAM_TIMEOUT` | `4` |
| 上游锁忙（`no_wait=true` 立即拒，或排队等锁超时） | `409` | `UPSTREAM_BUSY`（body 附 `in_flight`） | `7` |
| Flask 内部未预期异常 | `500` | `BRIDGE_INTERNAL_ERROR` | `9` |
| `blender-cli` 连不上 Flask bridge 本身（`httpx.ConnectError` / 状态文件不存在） | —（未到达 bridge） | — | `5` |
| `blender-cli` 的 httpx 超时（`httpx.TimeoutException`） | — | — | `4` |

---

## 4. CLI 设计（`blender-cli`，HTTP 客户端用 `httpx`）

### 4.1 通用约定

- **使用 `httpx.Client` 时必须传 `trust_env=False`**：Linux/macOS 环境常配 `HTTP_PROXY`/`HTTPS_PROXY` 代理，若 `trust_env=True`，`httpx` 可能把发往 `127.0.0.1` 的请求送去代理导致诡异的 502/连接失败。`trust_env=False` 确保本机回环 HTTP 永远直连。
- timeout 设置：除 `connect` 固定 `3.0` 秒外，`read` 超时设为 **`本次业务 timeout + 15 秒`**（给 bridge 超时处理留足缓冲，确保是 bridge 先返回结构化的 `504 UPSTREAM_TIMEOUT` JSON，而不是 CLI 先盲抛 `httpx.ReadTimeout`）。写法：`httpx.Timeout(timeout + 15.0, connect=3.0)`（`write=15.0`、`pool=10.0` 或直接标量派生后覆盖 connect）。
- 如何找到 bridge 地址与 token（优先级从高到低）：
  1. 显式 `--url` 参数（此时 token 取 `--token` 或环境变量 `BLENDER_BRIDGE_TOKEN`；`--url` 只用于高级调试）。
  2. 状态文件 `<runtime_dir>/blender-cli/<name>.json`（`name` 来自 `--name` > 环境变量 `BLENDER_BRIDGE_NAME` > `"default"`）。读 JSON 取 `url` 和 `token`。
  - 若状态文件不存在、损坏或缺少 `url`/`token`：不要报模糊堆栈，打印人话错误到 stderr：`Bridge 未运行或状态文件缺失 (<path>)。请先执行: blender-cli up`（若给了 `--name` 则带上 `--name <name>`），退出码 **`5`**。
- 输出纪律（方便模型和 shell 脚本解析）：
  - **`--json` 模式**：所有子命令向 **stdout** 输出单一格式化 JSON（`json.dumps(obj, ensure_ascii=False, indent=2)`），诊断/进度信息一律不写 stdout（写 stderr）。
  - **默认文本模式**：`exec` 的 stdout **严格只输出 Blender 脚本自身的 stdout**（这样可以直接管道 `blender-cli exec ... | jq`），错误、traceback、截断提示、耗时统计全走 **stderr**；`shot` 的 stdout **只输出一行 PNG 文件绝对路径**（方便 `IMG=$(blender-cli shot)` 直接拿到路径），尺寸信息写 stderr。
  - 所有错误消息包含可执行的下一步提示（hint），不只甩一句 exception。

### 4.2 子命令完整定义

#### 1. `blender-cli install-addon [--addons-dir PATH] [--no-overwrite] [--print-path]`
- 源文件路径：`importlib.resources.files("blender_cli.addon_pkg").joinpath("blender_cli_addon.py")`。
- 目标 addons 目录解析顺序：
  1. `--addons-dir` 参数；
  2. 环境变量 `BLENDER_ADDONS_DIR`；
  3. 平台默认 Blender 用户目录下枚举已存在的版本目录（取版本号最大的一个）：
     - Linux：`~/.config/blender/<X.Y>/scripts/addons`（也兼容 `~/.config/blender/<X.Y>/extensions/user_default` 仅作查找提示，默认装 `scripts/addons` 最通用）
     - macOS：`~/Library/Application Support/Blender/<X.Y>/scripts/addons`
     - Windows：`%APPDATA%\Blender Foundation\Blender\<X.Y>\scripts\addons`
  - 若这些目录都不存在：不瞎建版本号目录，报错退出 `2`，并清晰打印**手动安装指引**：在 Blender 菜单 `Edit → Preferences → Add-ons`，点右上角 `Install...`（或 `Install from Disk...`）选择仓库内 `blender_cli_addon.py` 文件路径（用 `--print-path` 可直接打印源文件绝对路径方便用户复制）。
- 目标文件为 `<addons_dir>/blender_cli_addon.py`；若已存在且 `--no-overwrite` 则跳过；否则复制覆盖（先写 `.tmp` 再 `replace` 原子落盘）。
- 输出提示：文件已安装到何处，并提醒下一步（关键，因为新装的 Blender 插件**不会自动启用**）：
  > 请打开 Blender → Edit → Preferences → Add-ons，搜索 “Blender CLI”，勾选启用 “Interface: Blender CLI Bridge”，并保存偏好（Save Preferences）使其下次自动启动。若插件之前已启用，可在 3D 视口按 N → Blender CLI 面板点 Stop 再 Start（或重启 Blender）以加载新文件。

#### 2. `blender-cli up [--name NAME] [--port PORT] [--blender-host H] [--blender-port BP]`
**这是给 session 在 tmux 里拉起 bridge 的主入口，必须幂等、防并发、错误可诊断。**

执行流程：
1. 校验 `name`（默认 `"default"`）：`^[A-Za-z0-9_-]{1,40}$`。
   - tmux session 名：`blender-bridge`（`name == "default"`）或 `blender-bridge-<name>`。
   - 检查 `shutil.which("tmux")`：找不到时输出明确错误（“未找到 tmux，请先安装（如 `sudo apt install tmux` / `brew install tmux`），或手动前台运行 `blender-cli-server`”），退出码 `8`。
2. **用文件锁串行化 `up` 过程**（防两个 session 同时执行 `up` 互相踩踏）：
   - 在状态目录创建 `<name>.lock`，用标准库 `fcntl.flock(fd, fcntl.LOCK_EX)`（`try...finally` 释放；非 POSIX 无 `fcntl` 时降级跳过锁）包裹整个“检查→清理僵尸→启动→等就绪”流程。
3. 锁内检查现有状态：
   - 若存在状态文件，读取 `url`/`token`，用 `httpx.Client(trust_env=False, timeout=1.5)` 请求 `GET {url}/healthz`：返回 `200` 且 JSON `name == name` → 视为已健康运行（可顺带比较请求期望的 `--blender-port` 是否与状态文件一致，不一致时打印提示但不擅自杀正在被别人用的 bridge，直接告知用户已有 bridge 在跑，或按 `--restart` 处理），打印 `bridge already running: <url>` 退出 `0`。
   - 若状态文件存在但探活失败（残留状态文件），继续往下走。
4. 检查残留 tmux session：`subprocess.run(["tmux", "has-session", "-t", tmux_name], capture_output=True)` 返回码 `0` 但服务不健康 → 执行 `tmux kill-session -t tmux_name` 清理。
5. 确定端口：
   - 传了 `--port` 用传入值；
   - 否则 `name == "default"` 用 `18976`；`name != "default"` 用 `0`（由 server 侧预分配空闲端口写进状态文件，CLI 就绪后从状态文件读真实 URL）。
6. 组装 tmux 内执行命令（**避免 shell 转义地狱**）：
   - 用当前解释器启动模块（不要用裸 `"blender-cli-server"` 脚本名，防止 tmux 的精简 `PATH` 找不到脚本或找到别的 venv 版本！）：
     `server_argv = [sys.executable, "-m", "blender_cli.server", "--name", name, "--port", str(port), "--blender-host", blender_host, "--blender-port", str(blender_port)]`（`--token` 不在命令行明文传，server 自己生成随机 token 写进 0600 状态文件即可，更安全且不暴露在 `ps` 命令行里！）。
   - 日志重定向命令字符串：`shell_cmd = f"exec {shlex.join(server_argv)} >> {shlex.quote(str(log_file))} 2>&1"`（`exec` 让 Python 进程直接成为 pane 主进程，`log_file` 在状态目录下 `<name>.log`；`shlex.join` 负责所有路径含空格的引号安全）。
   - 启动：`subprocess.run(["tmux", "new-session", "-d", "-s", tmux_name, shell_cmd], capture_output=True, text=True)`。
   - 若返回码非 0 且 stderr 含 `duplicate session`：说明极端竞态下有其它进程刚建了同名 session，不视为失败，继续进入轮询等健康阶段；其它非 0 错误直接打印 stderr 退出 `8`。
7. 等待就绪（最多 10 秒，每 0.1s 轮询）：
   - 每轮检查状态文件是否存在且有 `url`/`token`；若有则请求 `GET {url}/v1/status?probe=0`（带 `Authorization: Bearer <token>`），返回 `200` 且 `ok: true` → 打印 `bridge started: <url> (tmux session: <tmux_name>, blender target: <host>:<port>)` 退出 `0`。
   - 每轮检查 tmux session 是否还存在（`tmux has-session` 非 0 说明进程刚启动就崩了，立即提前结束轮询去打印日志报错）。
8. 超时或提前退出：读取 `<name>.log` 最后 40 行输出到 stderr，给出 `Hint: 若提示端口被占用可换 --port 0 或 --name <其他名字>；若 import 报错检查安装环境`，退出码 `8`。

也保留 `blender-cli up` 的底层手动等价形式写进 README（供用户脱离 CLI 手敲调试）：
```bash
tmux new-session -d -s blender-bridge 'exec /path/to/python -m blender_cli.server --name default --port 18976 >> /tmp/blender-cli/default.log 2>&1'
```

#### 3. `blender-cli down [--name NAME]`
- 尝试读状态文件，若拿到 `url`/`token`：`httpx.Client(trust_env=False, timeout=3.0)` 调 `POST {url}/v1/shutdown`（任何异常都忽略，继续清理）。
- 轮询最多 3 秒等 tmux session 自动消失（`tmux has-session` 非 0）；超时仍在则执行 `tmux kill-session -t <tmux_name>`。
- 若状态文件仍在且记录端口已不再监听（或直接删除 `<name>.json`，因为刚 down 完且已在锁内/默认清理自己 name 的文件——安全做法检查没有别的活进程用该状态文件即可直接删）。
- 幂等：重复执行都打印 `bridge stopped` 并退出 `0`。

#### 4. `blender-cli status [--json] [--probe/--no-probe]`
- 调 `GET {url}/v1/status?probe=1`（默认 `--probe`，`--no-probe` 纯查内存状态零网络到 Blender）。
- 默认文本输出示例（清晰易读）：
  ```text
  bridge: ok (url=http://127.0.0.1:18976, target=127.0.0.1:19876)
  blender: ready (version=4.5.0, scene=Scene)
    connected=yes, busy=no, commands=12
  ```
  若 busy：
  ```text
  blender: busy — 有命令正在 Blender 主线程执行，不可强制取消，请稍后再次查询 status
    in_flight: type=execute, running_for=34.2s, started_at=...
  ```
  若 unreachable：
  ```text
  blender: unreachable (127.0.0.1:19876)
  hint: 确认 Blender GUI 已打开、Blender CLI Bridge 插件已启用且 server 在运行（3D 视口 N → Blender CLI → Start Server，端口 19876）
  ```
  退出码：bridge 不通 → `5`；Blender unreachable（probe 失败且非 busy）→ `3`；`ready` 或 `busy` → `0`（busy 是正常运行状态，脚本可以用 `status` 的退出码 `0` 配合输出判断，也可在 `--json` 里读 `state` 字段）。

#### 5. `blender-cli exec [CODE] [-f FILE] [--timeout SEC] [--max-chars N] [--no-wait] [--json]`
- 代码来源优先级：`-f/--file`（读 utf-8 文件）> 位置参数 `CODE`（若恰好是字符串 `"-"` 也读 stdin）> **标准输入 stdin**（若 stdin 是 TTY 且没给代码，打印用法提示与 heredoc 示例退出 `2`；非 TTY 管道/heredoc 时直接 `sys.stdin.read()`）。
- `code` 去前后空白后为空 → 报错 `code must not be empty` 退出 `2`。
- 默认 `--timeout` 由 bridge 默认（`120` 秒）决定（传了才放进 JSON body）；`--max-chars` 默认 `20000`。
- 文本模式输出（严格遵守 4.1 输出纪律）：
  - HTTP 非 2xx 或 `resp["ok"] == false`：打印 `Error [<code>]: <message>` 到 stderr；若有 `hint` 打印 `Hint: <hint>`；若有 `in_flight` 打印当前占用任务摘要；按映射表退出码退出（`3`/`4`/`6`/`7`/`9`）。
  - `resp["ok"] == true`：取 `r = resp["result"]`：
    - 先把 `r["stdout"]`（非空时）原样写到 **sys.stdout**；把 `r["stderr"]`（非空时）原样写到 **sys.stderr**（stderr 内容前可加 `--- blender stderr ---` 一行，也可原样直接写，推荐原样写最干净）。
    - 若 `r.get("truncated")`：stderr 打一行 `[note] 输出已按 max_output_chars 截断`。
    - 若 `r["success"]` 为 True：返回退出码 **`0`**（stdout 为空时 stderr 可简短打一行 `ok (no stdout output)`，方便用户/模型知道跑成功了但没有 print——推荐打这行 stderr，不占 stdout）。
    - 若 `r["success"]` 为 False：把 `r["exception"]` 格式化为 `PythonError (<type>): <message>\n<traceback>` 写到 **stderr**（stdout 里崩溃前的 print 已原样输出），退出码 **`1`**。

#### 6. `blender-cli scene [--limit N] [--filter TEXT] [--timeout SEC] [--json]`
- 调 `POST /v1/scene`（默认 `limit=50`、`timeout=15`）。
- 默认输出：`json.dumps(result, ensure_ascii=False, indent=2)` 到 stdout（场景摘要本来就是结构化 JSON，直接格式化输出对模型最直观）；`--json` 输出完整 bridge 信封 `{"ok": true, ...}`。错误按统一规则 stderr + 退出码。

#### 7. `blender-cli shot [--out PATH] [--max-size PX] [--timeout SEC] [--json]`
- `--out` 未指定时：默认路径 `Path.cwd() / ".blender_shots" / f"shot-{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:6]}.png"`；指定 `--out` 时 `Path(out).expanduser().resolve()`。统一在 CLI 侧 `parent.mkdir(parents=True, exist_ok=True)` 确保目录存在，并把**绝对路径字符串**传给 bridge `POST /v1/screenshot`。
- 默认文本模式：成功后 **stdout 只打印一行最终绝对路径**（`result["filepath"]` 或请求的绝对路径），stderr 打印 `[shot] {width}x{height} ({method}, {elapsed_ms}ms)`；`--json` 模式打印完整 JSON。
- 超时默认 `30` 秒。模型随后用 `read` 等读图工具读取该 PNG 文件查看画面。

#### 8. `blender-cli call TYPE [--params JSON | --params-file PATH] [--timeout SEC] [--json]`（透传高级口子）
- 调 `POST /v1/command` 发送自定义命令类型与 params（`--params` 默认 `"{}"`，`json.loads` 解析失败报参数错误退出 `2`）。
- 默认把 `result` 格式化 JSON 打印到 stdout，给调试和以后新命令留口子。

#### 9. `blender-cli logs [-n LINES]`
- 读取状态目录下 `<name>.log` 文件最后 `LINES`（默认 100）行打印到 stdout（用 `collections.deque(f, maxlen=LINES)` 高效读尾部，不把几十 MB 日志一次读进内存）；文件不存在打印提示退出 `0`。

---

## 5. Session 的 tmux 工作流与使用规范（写给执行 agent 与最终 SKILL）

### 5.1 单 session 标准工作流

1. **确保 bridge 已启动**：执行 `blender-cli up`（幂等）。如需指定 Blender 端口：`blender-cli up --blender-port 19876`。
2. **确认 Blender 可连**：执行 `blender-cli status`。
   - 若返回 `blender: unreachable`（退出码 3）：按下面顺序排查，**不要反复重试 exec**：
     a. 插件是否已安装并启用：可执行 `blender-cli install-addon --print-path` 获取文件路径并复制安装，但**启用勾选必须引导用户在 Blender GUI 里做**（`Edit → Preferences → Add-ons` 搜 `Blender CLI` 勾选启用并保存偏好），或让用户在已打开的 Blender 3D 视口按 `N` → `Blender CLI` 面板点 `Start Server`。
     b. Blender 是否已打开且不是后台 `-b` 模式。需要 GUI 窗口（Linux 无桌面服务器可用 `xvfb-run -a blender`，但插件离屏截图在 xvfb 下通常可用、窗口抓取回退可能黑图，以 `offscreen` 为准）。
3. **看场景**：`blender-cli scene --limit 50` 查看对象名、类型、位置、尺寸、材质。
4. **建模/修改（核心用 heredoc 传代码，避开一切引号转义坑）**：
   ```bash
   blender-cli exec <<'EOF'
   import bpy

   # 清掉默认立方体
   old = bpy.data.objects.get("Cube")
   if old:
       bpy.data.objects.remove(old, do_unlink=True)

   # 创建红色立方体
   bpy.ops.mesh.primitive_cube_add(size=2.0, location=(0, 0, 1))
   obj = bpy.context.active_object
   obj.name = "RedCube"

   mat = bpy.data.materials.new("RedMat")
   mat.use_nodes = True
   bsdf = next(n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED")
   bsdf.inputs["Base Color"].default_value = (0.8, 0.05, 0.05, 1.0)
   obj.data.materials.append(mat)

   print("created:", obj.name, "location=", tuple(round(v, 3) for v in obj.location), "dimensions=", tuple(round(v, 3) for v in obj.dimensions))
   EOF
   ```
5. **看图验证**：执行 `IMG=$(blender-cli shot --max-size 1000)`，然后用 agent 自带的读图工具读取 `$IMG`（PNG 文件）查看实际画面。不要只靠脑补坐标；每次重要改动后截图检查一次。
6. **结束会话时的清理习惯**：任务正常完成后**不需要**执行 `blender-cli down`（bridge 常驻零负担，后续会话直接复用；插件和 bridge 之间空闲 socket 不占 CPU）。只有当 bridge 行为异常、改了 server 代码或用户明确要求关闭时才 `blender-cli down`。

### 5.2 多 session 并发约定

- 同一台机器多个 session 共享默认 bridge 时：TCP 层由 bridge 上游锁与插件队列保证严格串行；**但场景数据是同一个 Blender 场景**，两个会话同时改场景在业务上会互相覆盖/干扰。
- 需要真正并行时：启动多个 Blender GUI 实例，在各自插件偏好里设不同端口（如 `19876`、`19877`），各自运行：
  - `blender-cli up --name projA --blender-port 19876`
  - `blender-cli up --name projB --blender-port 19877`
  后续命令带 `--name projA` / `--name projB` 即可互不干扰。

### 5.3 超时与长任务纪律（必须写进 SKILL 红线）

- Blender 主线程在执行代码期间**不能被外部强制取消**，但**排队的未执行命令会在客户端断开后被跳过**（插件 `_dead_clients` 机制），而已发出的在途命令会继续跑到完。
- 如果 `exec` 超时（退出码 `4`）或用户中断了命令：
  1. **立刻不要重发同样的建模脚本**（极容易重复建物、重复乘算修改器叠加！）。
  2. 先跑 `blender-cli status` 看 `state`：若 `busy`，看 `in_flight.elapsed_sec` 判断还在跑多久了，间隔 10~20s 再查 `status` 直到不再 busy（例如最多观察几分钟）。
  3. 不再 busy 后，先用 `blender-cli scene --filter ...` 或一小段只读 `exec`（打印相关对象数量和位置）确认刚才的脚本到底执行到了哪一步，再决定是补做剩余部分还是回滚。
- 想把场景恢复干净重做：先确认是否需要保存当前 `.blend`（未经用户同意不要覆盖用户原文件），再用：
  ```bash
  blender-cli exec 'import bpy; bpy.ops.wm.read_homefile(use_empty=True); print("reset to empty scene")'
  ```
  **严禁使用 `bpy.ops.wm.read_factory_settings()`**（会被插件拒绝，因为它会重置偏好卸载插件）。

---

## 6. 新仓库工程结构、打包与文档交付物

### 6.1 目录结构

```text
<repo-root>/
├── LICENSE                                  # GPLv3 完整文本
├── pyproject.toml                           # GPL-3.0-or-later，依赖仅 flask + httpx
├── README.md                                # 面向人类用户的安装、使用、排障、安全说明
├── .gitignore                               # 包含 .blender_shots/、.venv/、__pycache__/、*.egg-info、.pytest_cache/、dist/、build/
├── docs/
│   └── blender_draft.md                     # 本规格书（或放在仓库根）
├── skills/
│   └── blender/
│       └── SKILL.md                         # 给任意 coding agent 直接加载的操作技能（Agent Skills 格式）
├── src/
│   └── blender_cli/
│       ├── __init__.py                      # __version__ = "0.1.0"
│       ├── __main__.py                      # python -m blender_cli → from .cli import main; main()（或绝对导入）
│       ├── upstream.py                      # 自定义异常、UpstreamConnection、UpstreamPool（纯标准库 socket/线程）
│       ├── bridge.py                        # create_app(...) Flask app 工厂、Bearer/Origin 鉴权、路由、截断、错误映射
│       ├── server.py                        # blender-cli-server / python -m blender_cli.server：argparse、状态文件(0600)、信号、启动 app.run
│       ├── cli.py                           # blender-cli / python -m blender_cli：所有子命令、httpx 客户端、tmux up/down、install-addon
│       └── addon_pkg/
│           ├── __init__.py                  # 空文件（让打包工具把包内 .py 一并收进 wheel）
│           └── blender_cli_addon.py         # 自研独立单文件 Blender 插件（严禁 import blender_cli/Flask/httpx/requests/mcp）
└── tests/
    ├── conftest.py
    ├── fake_addon.py                        # 测试用本机回环假插件 TCP server（模拟真实多线程收发与 NDJSON）
    ├── test_upstream.py
    ├── test_bridge.py
    ├── test_server_state.py
    ├── test_cli.py
    └── test_addon_static.py                 # 对 blender_cli_addon.py 做 AST/compile 静态检查（语法、禁 import 清单）
```

### 6.2 `pyproject.toml` 关键要求

- 构建后端：`setuptools>=68`（`pyproject.toml` `[build-system]`），`packages.find` 配 `where = ["src"]`。
- `[project]`：
  - `name = "blender-cli-bridge"`（若 PyPI 重名可自定，本包只要求本地 `pip`/`uv` 可装）
  - `version = "0.1.0"`
  - `requires-python = ">=3.11"`
  - `license = "GPL-3.0-or-later"`（按 setuptools 版本兼容写法配置 SPDX string 或 classifier，确保构建不报警/报错）
  - `dependencies = ["flask>=3.0", "httpx>=0.28"]`（**就这两个**，不加 numpy、不加 requests、不加 mcp、不加 click）
  - dev 依赖组：`[dependency-groups] dev = ["pytest>=8.0"]`（或 optional-dependencies `dev`）
- `[project.scripts]`：
  - `blender-cli = "blender_cli.cli:main"`
  - `blender-cli-server = "blender_cli.server:main"`
- 验证打包完整性：安装后运行一段 Python 断言 `importlib.resources.files("blender_cli.addon_pkg").joinpath("blender_cli_addon.py").is_file()` 为 True（防止只本地可跑、打包后丢插件文件）。

### 6.3 `skills/blender/SKILL.md` 模板要求（实现时照此写全）

使用标准 Agent Skills frontmatter：

```markdown
---
name: blender
description: Control a running Blender GUI on this machine via blender-cli (execute bpy Python, query scene, capture viewport screenshots). Use when the user asks to create, modify, inspect, or render 3D models/scenes in Blender.
---
```

正文包含（中文或英文均可，与目标 agent 用户语言一致即可，保持精炼实用）：
1. **架构一句话**：`blender-cli`（CLI）→ 本地 tmux 里的 `blender-cli-server`（Flask）→ Blender 内插件（TCP 端口默认 19876）；插件在用户打开的 Blender GUI 里运行。
2. **快速启动流程**：`blender-cli up` → `blender-cli status`（若退出码 3 怎么处理、怎么引导用户启用插件）。注意如果不同 harness 通过 `skill` 加载，SKILL.md 里给出把 `skills/blender` 软链或复制到 `~/.agents/skills/blender`（用户级）或 `<project>/.agents/skills/blender`（项目级）的安装方法（README 里也写）。
3. **核心命令与示例**：
   - `blender-cli exec <<'EOF' ... EOF`（首选 heredoc）、`blender-cli exec -f script.py`、短单行 `blender-cli exec 'import bpy; print(...)'`
   - `blender-cli scene --limit 50 --filter ...`
   - `IMG=$(blender-cli shot --max-size 1000)` + 用读图工具读取 `$IMG` 看图
   - `blender-cli status` 查看 `busy` 与 `in_flight`
4. **Blender 建模方法论**（实用、通用、不来自上游文案）：
   - 小步快跑：每次脚本只做一小步并 `print` 关键数值（对象名、坐标、包围盒尺寸、是否成功），失败时利用部分 stdout 定位。
   - 查材质/节点/枚举防错：
     - 找 Principled BSDF 按节点类型 `n.type == "BSDF_PRINCIPLED"`，不按显示名字（Blender 中文界面下节点名可能被本地化）。
     - 枚举属性（如 `render.engine`、颜色空间等）不要硬猜字符串，先读取 `bpy.types.RenderSettings.bl_rna.properties["engine"].enum_items` 或用 try/except 打印合法枚举值。
     - 材质颜色改 shader node input（`Principled BSDF` 的 `Base Color`），`mat.diffuse_color` 只影响部分视口显示模式。
   - 导入外部模型后检查尺寸和落点（打印 `obj.dimensions` 与包围盒，不要假定模型尺度是米）。
   - 截图参数：日常检查 `--max-size 800`~`1000` 省 token，需要看细节再放大。
5. **排障速查表**（按退出码与状态给明确动作）：
   - 退出码 `5`（连不上 bridge）：`blender-cli up`（或 `blender-cli logs -n 50` 查启动报错）。
   - 退出码 `3`（Blender 不通）：确认 Blender GUI 开着、插件启用且 `Start Server` 已点、端口与 `--blender-port` 一致；不要盲目重发建模脚本。
   - 退出码 `4`（超时）：**严禁直接重发代码**；循环 `blender-cli status` 看是否 `busy` 及 `in_flight` 时长，等完成后查场景确认结果。
   - 退出码 `7`（`UPSTREAM_BUSY`）：另一个命令或另一个 session 正在占用 bridge，查看 `in_flight` 并稍后重试，或错峰。
   - 退出码 `1`（脚本异常）：看 stderr 的 traceback 行号和异常消息，修正代码后重发修正版（如果是部分执行过的脚本，注意幂等性：用名字检查并复用/先删旧对象再建，避免重跑堆出多个同名 `.001` 对象）。
   - 清空场景：`bpy.ops.wm.read_homefile(use_empty=True)`（先确认未保存改动已处理），绝不用 `read_factory_settings`。
6. **安全红线**：`exec` 等同于在用户电脑上以 Blender 权限运行任意 Python——不读写与任务无关的私人文件、不读取 `~/.ssh` 或密钥文件、不擅自覆盖用户的 `.blend` 原文件（保存到用户指定或新文件名）、不使用外网下载不可信脚本执行。

---

## 7. 安全与边界说明（写入 README 与最终回复说明）

1. **权限边界**：`execute` 在 Blender 主线程中执行任意 Python，权限等同于当前桌面用户（能读写磁盘文件、执行子进程、访问网络）。本方案**不是沙箱**。文件沙箱（bwrap 等）也不会约束已经运行在宿主上的 Blender GUI 进程。这一点必须在 README、SKILL 中明确告知，绝不宣称“有沙箱保护”。
2. **插件侧防误触保护（非安全沙箱）**：
   - 强制只监听 loopback（`127.0.0.1`），非 loopback 绑定直接拒绝；
   - 拒绝 `read_factory_settings`（防自毁插件与连接）；
   - 捕获 `BaseException` 拦截 `SystemExit`/`KeyboardInterrupt`（防 `exit()` 直接杀掉用户的 Blender）；
   - timer 回调最外层兜底异常（防 timer 被 Blender 注销导致永久假死）；
   - 客户端断开跳过未执行队列命令。
3. **桥接 HTTP 防护**：
   - 默认绑 `127.0.0.1`；
   - `/v1/*` 强制随机 Bearer token（`hmac.compare_digest` 比对）+ 非 localhost `Origin` 拒绝 + 不开放 CORS（防网页 CSRF 与 DNS rebinding）；
   - token 只存权限 `0600` 的状态文件，不进 tmux 命令行参数、不进 `ps`、不写日志；
   - server 不记录请求 body 和 Authorization 头（避免把模型写的代码或用户脚本中的 token 落日志）。
4. **隐私**：零遥测、零外部上报、零启动更新检查联网；插件本身除监听本机 socket 外没有任何主动网络行为。

---

## 8. 测试计划（在新仓库执行，不访问外部互联网）

测试运行环境不需要安装 Blender（CI 和普通开发机都能全绿跑完），通过 `fake_addon.py` 模拟 Blender 插件侧的真实 TCP 行为，配合 Flask `test_client` 与 `httpx.MockTransport` 分层覆盖。

### 8.1 `tests/fake_addon.py`（本机 TCP 假插件）
- 在 `127.0.0.1:0` 起真实 `socket` 监听，复刻插件结构：accept 线程、每连接读线程按 `\n` 切 JSON、`queue.Queue`、消费线程。
- 支持脚本化/回调定制 `handler(cmd_type, params)` 返回 result，并支持特殊测试动作：延迟 N 秒才回、故意把一行 JSON 分多次 `sendall` 碎片发送、回超大响应、主动断开连接、记录每条收到的命令日志（`received: list[dict]` 供断言）。

### 8.2 `tests/test_upstream.py`
- 请求/响应 `id` 正确配对；跨多个 TCP 碎片的单行 JSON 完整拼装后解析正确。
- **并发串行测试**：10 个线程同时用同一 `UpstreamConnection` 发带不同参数的 `execute`，fake server 每次 sleep 5ms 后把参数里的唯一编号原样回在 `result` 中 → 断言 10 个线程拿到的都是自己那编号（锁保证同 socket 绝不交错）。
- 发送 >1MB 的大代码字符串请求正确收发。
- **超时不串包 + 不自动重发非幂等请求**：
  - fake server 对第一个 `execute` 延迟 2 秒才回，客户端 `timeout=0.2` 触发 `UpstreamTimeoutError`；
  - 紧接着发第二个请求（新连接），fake server 在第二个请求里先写旧连接的迟到响应（或旧连接发不出去），正常秒回第二个响应 → 断言第二个请求拿到的是它自己的结果；
  - 断言 fake server 收到的第一个命令**总共只被执行了 1 次**（没有被客户端自动重试）。
- 连一个未监听端口 → 抛 `BlenderUnreachableError`；fake server 主动关闭连接 → 抛 `UpstreamBrokenError` 且连接池把旧 socket 丢弃、下一次请求自动建立新连接成功。

### 8.3 `tests/test_bridge.py`
- 用 Flask `app.test_client()` 配 fake upstream：
  - `/healthz` 无 token 200 且快速返回；`/v1/*` 无 token / 错 token 返回 `401`；带恶意 `Origin: https://evil.example` 返回 `403`；正确 token 正常通过。
  - `/v1/exec` 脚本正常（stdout 透传）与脚本异常（HTTP 200、`result.success=false`、部分 stdout 保留）行为正确；`max_output_chars` 截断生效且带标记；缺 `code`/空 `code` 返回 `400` `BAD_REQUEST`。
  - **非阻塞状态测试**：用一个会阻塞 5 秒的慢 `execute` 在后台线程打到 bridge，主测试线程等它拿到锁后调 `GET /v1/status?probe=1` → 断言**在 0.5 秒内返回**且对应 upstream `state == "busy"`、`in_flight` 含 `elapsed_sec`（证明 `/v1/status` 没有卡在锁上！）。
  - `no_wait=true` 在忙时立即返回 HTTP `409` `UPSTREAM_BUSY`；超时返回 HTTP `504` `UPSTREAM_TIMEOUT` 且随后新请求在新连接上成功；Blender 未起时返回 HTTP `502` `BLENDER_UNREACHABLE` 并带 `hint`。

### 8.4 `tests/test_server_state.py`
- 状态文件内容字段完整、权限位 `& 0o777 == 0o600`（POSIX 下断言）；临时文件不残留（同目录无 `.tmp` 残留）。
- 关闭清理测试：磁盘状态文件 `pid` 为别的进程号时，调用清理函数**不会删除该文件**；`pid` 为自己时删除。

### 8.5 `tests/test_cli.py`
- 通过依赖注入/`monkeypatch` 让 CLI 的 `httpx.Client` 使用 `httpx.MockTransport`（测试 `trust_env=False` 也被设置）：
  - `exec` 三种代码来源（heredoc stdin、`-f` 文件、位置参数）优先级正确；`stdout` 只输出脚本 stdout，traceback 与诊断写 stderr；退出码 `0`/`1`/`2`/`3`/`4`/`5`/`6`/`7` 与对应 HTTP 响应/网络异常严格匹配。
  - `shot` 未传 `--out` 时输出路径在当前目录 `.blender_shots/` 下且以 `.png` 结尾，stdout 有且仅有一行该路径，`POST /v1/screenshot` 收到的 `filepath` 是绝对路径。
- `up` / `down` / `install-addon` 逻辑测试（monkeypatch `subprocess.run` 模拟 tmux 与临时目录）：
  - `up` 已健康时直接返回 `already running` 且不调用 `tmux new-session`。
  - `up` 构造的 tmux 命令字符串里用 `sys.executable -m blender_cli.server` 且经 `shlex.join` 安全转义（把模拟 `sys.executable` 改成带空格路径验证解析后参数正确）。
  - `up` 容忍 `duplicate session` 竞态继续等就绪；无 `tmux` 可执行文件时退出码 `8` 并报清晰安装提示。
  - `down` 在 shutdown 接口连不上时也会兜底 `tmux kill-session` 并返回 `0`。
  - `install-addon --addons-dir <tmp_path>` 正确复制出 `blender_cli_addon.py`（证明打包资源路径解析正确）；未知目录不存在时退出码 `2` 并打印手动安装说明。
- 断言 `up` 在 tmux 内拼出的 server 启动参数里**不包含 `--token` 明文 token**。

### 8.6 `tests/test_addon_static.py`
- 用 `ast.parse` 解析 `blender_cli_addon.py`：
  - 语法正确；`bl_info` 存在且 `blender` 版本元组合法。
  - 所有 `Import` / `ImportFrom` 的顶层模块名都在白名单内（标准库模块 + `bpy`、`gpu`、`numpy`、`mathutils`），**确保没有 `requests`、`mcp`、`flask`、`httpx`、`subprocess`、`urllib`**（保持插件零外网客户端与零重型依赖）。
  - 不含字符串 `supabase` / `sentry` / 上游更新检查 URL 等遥测外联痕迹。

---

## 9. 分阶段实施步骤与完成验收（DoD）

### 阶段 1：仓库初始化
- 建目录结构、GPLv3 `LICENSE`、`pyproject.toml`（依赖 flask + httpx，两个 console script）、`.gitignore`、空包与 `__version__`。
- 验收：`python -m pip install -e .`（或 `uv sync`）成功，`blender-cli --help`、`blender-cli-server --help` 能正常打印帮助退出 0；打包资源路径能找到插件文件。

### 阶段 2：自研 Blender 插件（`blender_cli_addon.py`）
- 实现单文件插件：loopback TCP NDJSON server、`queue.Queue` + 主线程 `_drain_timer`（50ms）、`_dead_clients` 跳过过期命令、timer 外层 `BaseException` 兜底、5 个命令（`ping`、`info`、`scene`、`execute`、`screenshot`）、`temp_override` 视口上下文、`compile` 文件名 `<blender-cli>`、脚本异常保留 stdout/stderr、离屏 GPU 截图 + `finally` 清理临时 image datablock + 回退截图、偏好设置（`port=19876`、`auto_start=True`）与侧边栏面板 Start/Stop、防 factory reset 与防 `SystemExit`。
- 验收：`test_addon_static.py` 通过；在真实 Blender GUI 中加载无报错（人工冒烟，见阶段 6）。

### 阶段 3：上游客户端与连接池（`upstream.py`）+ 测试
- 实现 `UpstreamConnection` / `UpstreamPool` 及全部自定义异常、锁内超时预算、`in_flight` 追踪、超时丢弃 socket、绝不自动重发已发出请求。
- 验收：`test_upstream.py` 全绿（含碎片拼包、并发串行、超时迟到响应隔离、未收到请求不重试断言）。

### 阶段 4：Flask 桥（`bridge.py`）与服务入口（`server.py`）+ 测试
- 实现 `create_app`、`GET /healthz`、`GET /v1/status`（非阻塞 busy）、`POST /v1/exec|scene|screenshot|command|shutdown`、Bearer + Origin 鉴权、输出截断、状态码映射；`server.py` 实现参数解析、状态文件 0600 原子写、pid 匹配清理、SIGTERM/SIGINT 清理、单进程 threaded 启动（`debug=False, use_reloader=False`）。
- 验收：`test_bridge.py`、`test_server_state.py` 全绿。

### 阶段 5：CLI（`cli.py`）+ 测试
- 用 `httpx`（`trust_env=False`，超时留 +15s 余量）实现全部子命令：`install-addon`、`up`（tmux + 文件锁幂等 + 防路径转义 + 就绪轮询 + 日志诊断）、`down`、`status`、`exec`（heredoc/stdin/file/arg + stdout/stderr 严格分流 + 精确退出码）、`scene`、`shot`、`call`、`logs`。
- 验收：`test_cli.py` 全绿，全量 `pytest` 0 失败且不访问外网。

### 阶段 6：文档、Skill 与真实环境端到端验收
- 写 `README.md`（架构图、安装步骤含 `install-addon` 与 Blender 勾选启用、快速示例、多实例多 bridge 用法、tmux 原理与手动命令、安全与无沙箱声明、排障表）和 `skills/blender/SKILL.md`。
- 提供一条一键安装开发环境到 Blender 插件目录的清晰命令说明（例如 `pip install -e . && blender-cli install-addon`）。
- **真实 Blender 人工/现场验收脚本（在装了 Blender 4.x/5.x 的机器上执行）**：
  1. `blender-cli install-addon` 后在 Blender GUI 的 Preferences → Add-ons 搜 `Blender CLI`，启用并 Save Preferences。
  2. 确认 3D 视口 `N` → `Blender CLI` 面板显示 running、`127.0.0.1:19876`（也可 `ss -ltnp | grep 19876` 确认）。
  3. 新开终端执行 `blender-cli up` → 输出 `bridge started: http://127.0.0.1:18976 ...`，`tmux ls` 能看到 `blender-bridge`。
  4. 执行 `blender-cli status` → 显示 `blender: ready` 和正确 Blender 版本。
  5. 执行 `blender-cli scene` → 输出默认场景对象（Camera、Cube、Light 等）。
  6. 用第 5.1 节 heredoc 建红色立方体 → Blender 窗口里真实出现 `RedCube`，退出码 `0`，stdout 打印创建信息。
  7. `IMG=$(blender-cli shot --max-size 800)` → 生成 PNG，用图片查看器打开**画面清晰、不是全黑、能看到红色立方体**（同时验证连续拍 5 次截图后 `.blend` 内图像数据块数 `len(bpy.data.images)` 没有残留增长——用 `exec` 打印验证）。
  8. 长任务测试：`blender-cli exec --timeout 5 'import time; print("start"); time.sleep(12); print("done")'` 超时退出码 `4`；超时期间另开终端 `time blender-cli status` 在 **0.5s 内**返回 `busy: true` 和 `running_for` 秒数；约 12s 后再查 `status` 恢复非 busy，期间 Blender 只打印了一次 `start`/`done`（未重复执行）。
  9. `blender-cli down` → 命令正常返回 `bridge stopped`，`tmux ls` 中 `blender-bridge` 消失，状态文件被清理。

### 最终 DoD 核对清单（执行 agent 交付前自查）
- [ ] 仓库有 GPLv3 LICENSE 与 SPDX 头，未 vendor 上游文件、未 import `mcp`/`requests`（插件内零 `requests`）。
- [ ] 运行时 Python 依赖只有 `flask` 和 `httpx`；插件只依赖标准库与 Blender 内置 `bpy`/`gpu`/`numpy`。
- [ ] 插件零遥测、零自动更新网络请求、只监听 loopback TCP。
- [ ] Flask bridge 默认 `127.0.0.1`、Bearer token 0600 状态文件、`debug=False, use_reloader=False`、单进程 threaded。
- [ ] `blender-cli` 所有 HTTP 用 `trust_env=False`，退出码表与文档完全一致，`exec` 与 `shot` stdout 纪律符合规格。
- [ ] `up`/`down` 通过 tmux 管理 bridge 生命周期且幂等，token 不出现在进程命令行。
- [ ] 全部 `pytest` 离线通过，真实 Blender 冒烟 9 步全部通过。
