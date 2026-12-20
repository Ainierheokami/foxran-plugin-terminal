# 交互终端（foxran-plugin-terminal）

Foxran Agent 工具插件：真实的交互终端。伪终端（Windows 用 ConPTY）加完整的终端模拟，能跑 shell、需要输入确认的命令，以及 vim、htop、less、Claude Code 这类全屏程序。

- **agent** 用 `terminal` 工具开终端、敲字和按键、读屏、等输出停下或等某段文字出现。
- **操作员** 在 WebUI 侧栏的“终端”页实时看画面（xterm.js），点“接管”后键盘归自己，agent 暂时不能输入；也可以自己开终端。
- **位置**：会话绑定的宿主机项目（Windows 原生、Linux、WSL）和 `projects.yaml` 里的 SSH 目标；没绑项目的会话开在本会话的沙盒容器里（`docker exec`，和 `run_command` 同一个容器，目录 `/workspace`）；操作员还能在本机开。

## 工具

`terminal(action, ...)`，结果只给 agent 看。

| action | 用途 |
|---|---|
| `open` | 开终端：`target` 填 SSH 目标名，不填在项目目录（没绑项目时进沙盒容器）；`command` 直接跑某个程序，不填开 shell；`cwd`、`name`、`cols`/`rows` 可选。返回终端 id 和第一屏。 |
| `send` | `text` 原样敲进去（换行=回车），`keys` 依次按键：`Enter`、`Tab`、`Esc`、`Up`、`PageDown`、`F5`、`C-c`、`M-x`、`S-Tab`、`C-Left`、单个字符等。默认发完等画面停下（`idle_ms`，默认 1.5 秒）再返回；`wait_for` 改成等某段文字（正则，`^` `$` 按行）新出现。`paste=true` 按粘贴方式送多行文字。 |
| `read` | 读当前画面；`history` 另外给出上方多少行滚动历史。 |
| `wait` | 不输入，只等（画面停下 / `wait_for` / 程序退出 / 超时）。 |
| `resize` / `close` / `list` | 改大小、关闭、列出本会话的终端。 |

返回的画面是纯文本，光标处标 `█`；和上次一样时不重复整屏；上次之后滚出屏幕、还没给过的行会补上（最多 200 行），所以 shell 输出不会漏。等文字出现时只看发送之后新出现的内容，回显出来的命令行本身不算。

### 网页终端的按键栏

接管后终端下方有一排按键（触屏设备默认显示，电脑上点“按键”切换）：Esc、Tab、Ctrl / Alt（粘滞：作用于下一个键或下一个输入的字符）、方向键、^C ^D ^Z ^L ^R、Home End PgUp PgDn Del，以及手机键盘不好打的 `| ~ / - : \``。

末尾的“＋”添加自己的按键或组合键，长按（电脑上右键）编辑或删除，存在 `terminal.yaml`，各设备共用。写法：空格分隔，`C-` Ctrl、`M-` Alt、`S-` Shift 可叠加，引号里的文字原样输入，例如 `C-b d`（tmux 分离）、`Esc ":wq" Enter`（vim 保存退出）、`C-a k`。

### 等多久，工具自己判断

- **在 shell 提示符上发命令**：等命令结束，返回退出码。开 shell 时会装一个提示符钩子（bash、zsh、PowerShell），每条命令结束时输出一个看不见的 OSC 133 标记，带退出码；标记传不过来时（老版 Windows 控制台可能吞掉），按提示符重新出现判断，此时没有退出码。进度条、转圈一直在动也会等到命令真正结束。
- **命令中途画面长时间不动**（默认 8 秒，`command_idle_seconds`）：先回来，说明“命令还没结束，多半在等输入”，并给出光标所在行的提示；agent 回答用 `send`，接着等用 `wait`（会一直等到命令结束）。
- **其他情况**（全屏程序、REPL、确认提示里按键）：等画面稳定。只剩一两行在动（转圈、进度条、时钟）时也算稳定，并写明是哪几行在动、内容是什么；全屏程序定时整屏刷新时取一帧返回。
- **指定 `wait_for`**：等那段文字在发送之后新出现。
- 超时返回时也写明命令还在跑、哪几行在动，以及接下来该怎么等。

一次性的命令仍然用 `run_command`（更省）；终端用在要交互、要看界面、要持续操作一个程序的时候。

### 编程工具默认在终端里跑

装了这个插件后，`coding_agent` 调用的 Claude Code / Codex / agy 默认在终端里用它们自己的界面跑（设置“编程工具 → 优先在交互终端里跑”，可关）：

- 每一轮把提示词敲进工具的界面，终端一直开着，下一轮接着用同一个界面；画面停下来、且没有“esc to interrupt”这类在工作的提示（停多久算停在设置里调）就算这一轮做完，回复取这一轮输入行之后的画面，照常唤醒 agent。
- 中途问权限确认、让选菜单时这一轮也算做完：agent 用 `coding_agent send` 回答（原样敲进去再回车，如 `1`、`y`），特殊按键用 `terminal send`。`background_job cancel` / 任务面板的停止会按 Esc 打断。
- 操作员在“终端”页能看着它干活；任务面板的“在网页终端打开”直接跳到这个终端，要动键盘就点接管（接管期间 agent 的新一轮不会敲进去）。
- Claude Code 新对话用 `--session-id` 记下会话 ID，终端关掉后下一轮会 `--resume` 接着；Codex、agy 新对话拿不到会话 ID，终端关掉后从头开始。
- 关掉这个设置，或者终端服务起不来时，照旧用非交互模式在后台跑（`claude -p`、`codex exec`）。通用驱动（plain）总是后台跑。

在后台跑过的对话也可以切到终端里交互地接着：

- agent：`terminal(action="open", coding="<对话名>")`，在这段对话原来的位置（项目目录、WSL、SSH 目标）以交互模式接着（`claude --resume`、`codex resume`、`agy --conversation`），之后用 `send` 回答、读屏看进度。
- 操作员：任务面板里对话旁的“在网页终端打开”，跳到终端页并由你接管键盘。期间这段对话被锁住（显示“网页终端 t…（交互模式）”），`coding_agent` 不能再发新的一轮；关掉终端或程序退出后自动放开。
- 编程工具配置里可以加 `interactive_args`，只在交互界面下附加的参数。Windows 上走伪终端，也避开了 agy 输出接到管道时可能为空的问题。

## 权限与审批

- 宿主机项目和 SSH 目标只有超管能用（和 `run_command` / SSH 目标一样），已经开着的终端每次读屏、输入也重新核对发言人；子代理不能用 SSH 目标。没绑项目时终端在沙盒容器里，权限和沙盒里的 `run_command` 一样。
- 沙盒终端关掉后，`docker exec` 在容器里启动的进程不会自己结束：每个终端带 `FOXTERM_TAG` 进容器，关闭时和每 20 秒巡查时把已关终端留下的进程杀掉，免得撑满容器的进程数上限。
- 审批跟着会话（项目）或 SSH 目标自己的审批模式走：
  - 完全访问：从不问。
  - 自动：**开终端时问一次**（可以选“本会话允许”），之后的输入不再逐条问——终端里本来就能执行任意命令，操作员能在“终端”页实时看、随时接管或关闭。
  - 逐项确认：开终端时问，之后每条提交的输入（带回车的行）都按命令审批，拒绝就不发送。
- 设置 `approval: each_line` 时，非完全访问模式下每条提交的输入都按命令审批（只读命令在自动模式下直接放行）。
- 终端只属于开它的会话；操作员开的终端可以“交给会话”（填会话 ID）。

## 设置

设置页“插件配置”里编辑 `terminal.yaml`：默认大小、滚动历史、每个会话最多几个终端、空闲自动关闭、等待时间、等命令时多久没动先回来、是否装提示符钩子、编程工具是否优先在终端里跑、审批方式、各平台的 shell。需要宿主 4.13.0 及以上。

## 结构

- `native/`：foxterm，Rust 写的终端服务。`portable-pty`（Windows ConPTY / Unix openpty）+ `alacritty_terminal`（Alacritty 的终端模拟），axum 提供本机 HTTP / WebSocket。终端的查询（光标位置、颜色、窗口大小）由模拟器应答，不会让程序卡住。只监听 127.0.0.1，并校验插件生成的 token。
- `bin/`：预编译的 `foxterm-linux-x64`（musl 静态链接）和 `foxterm-windows-x64.exe`（只依赖系统 DLL）。
- `runtime/`：宿主托管服务（ADR 0011）用的 uv 项目，`launch.py` 按平台启动 `bin/` 里的 foxterm。第一次用到终端时宿主启动它。声明了 `keep_on_restart`（宿主 4.11.0 起）：宿主重启时不停，下次启动接回来，开着的终端不丢；插件停用、卸载时停掉。插件升级后，接回来的 foxterm 是旧版、又没有开着的终端时会自动换新版；有终端开着时先不换，等都关掉后再停用、启用一次插件即可换新。机器重启或 systemd 停服务时终端仍会结束。
- `backend/`：宿主进程里的胶水：工具、WebUI 接口、实时画面的 WebSocket 转发（校验 WebUI 的 ws-token）。
- `web/`：前端包源码，构建产物是根目录的 `index.umd.js`。

### 编译

```bash
cd native
cargo test --release
cargo build --release --target x86_64-unknown-linux-musl   # → bin/foxterm-linux-x64
cargo build --release --target x86_64-pc-windows-gnu       # → bin/foxterm-windows-x64.exe（需要 mingw-w64）
bash tests/smoke.sh target/release/foxterm                 # 起服务跑一遍 bash / less / 按键 / 退出码
```

其他平台（如 linux-arm64、macOS）编出来按 `foxterm-<linux|macos|windows>-<x64|arm64>` 命名放进 `bin/` 即可。

前端：`cd web && npm ci && npm run build`。测试（在宿主仓库里跑）：`.venv/bin/python -m pytest --import-mode=importlib <插件目录>/tests`。
