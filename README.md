# 交互终端（foxran-plugin-terminal）

Foxran Agent 工具插件：真实的交互终端。伪终端（Windows 用 ConPTY）加完整的终端模拟，能跑 shell、需要输入确认的命令，以及 vim、htop、less、Claude Code 这类全屏程序。

- **agent** 用 `terminal` 工具开终端、敲字和按键、读屏、等输出停下或等某段文字出现。
- **操作员** 在 WebUI 侧栏的“终端”页实时看画面（xterm.js），点“接管”后键盘归自己，agent 暂时不能输入；也可以自己开终端。
- **位置**：会话绑定的宿主机项目（Windows 原生、Linux、WSL）和 `projects.yaml` 里的 SSH 目标；操作员还能在本机开。

## 工具

`terminal(action, ...)`，结果只给 agent 看。

| action | 用途 |
|---|---|
| `open` | 开终端：`target` 填 SSH 目标名，不填在项目目录；`command` 直接跑某个程序，不填开 shell；`cwd`、`name`、`cols`/`rows` 可选。返回终端 id 和第一屏。 |
| `send` | `text` 原样敲进去（换行=回车），`keys` 依次按键：`Enter`、`Tab`、`Esc`、`Up`、`PageDown`、`F5`、`C-c`、`M-x`、`S-Tab`、`C-Left`、单个字符等。默认发完等画面停下（`idle_ms`，默认 1.5 秒）再返回；`wait_for` 改成等某段文字（正则，`^` `$` 按行）新出现。`paste=true` 按粘贴方式送多行文字。 |
| `read` | 读当前画面；`history` 另外给出上方多少行滚动历史。 |
| `wait` | 不输入，只等（画面停下 / `wait_for` / 程序退出 / 超时）。 |
| `resize` / `close` / `list` | 改大小、关闭、列出本会话的终端。 |

返回的画面是纯文本，光标处标 `█`；和上次一样时不重复整屏；上次之后滚出屏幕、还没给过的行会补上（最多 200 行），所以 shell 输出不会漏。等文字出现时只看发送之后新出现的内容，回显出来的命令行本身不算。

一次性的命令仍然用 `run_command`（更省）；终端用在要交互、要看界面、要持续操作一个程序的时候。

## 权限与审批

- 只有超管能用（和 `run_command` / SSH 目标一样）；子代理不能用 SSH 目标。
- 审批跟着会话（项目）或 SSH 目标自己的审批模式走：
  - 完全访问：从不问。
  - 自动：**开终端时问一次**（可以选“本会话允许”），之后的输入不再逐条问——终端里本来就能执行任意命令，操作员能在“终端”页实时看、随时接管或关闭。
  - 逐项确认：开终端时问，之后每条提交的输入（带回车的行）都按命令审批，拒绝就不发送。
- 设置 `approval: each_line` 时，非完全访问模式下每条提交的输入都按命令审批（只读命令在自动模式下直接放行）。
- 终端只属于开它的会话；操作员开的终端可以“交给会话”（填会话 ID）。

## 设置

设置页“插件配置”里编辑 `terminal.yaml`：默认大小、滚动历史、每个会话最多几个终端、空闲自动关闭、等待时间、审批方式、各平台的 shell。

## 结构

- `native/`：foxterm，Rust 写的终端服务。`portable-pty`（Windows ConPTY / Unix openpty）+ `alacritty_terminal`（Alacritty 的终端模拟），axum 提供本机 HTTP / WebSocket。终端的查询（光标位置、颜色、窗口大小）由模拟器应答，不会让程序卡住。只监听 127.0.0.1，并校验插件生成的 token。
- `bin/`：预编译的 `foxterm-linux-x64`（musl 静态链接）和 `foxterm-windows-x64.exe`（只依赖系统 DLL）。
- `runtime/`：宿主托管服务（ADR 0011）用的 uv 项目，`launch.py` 按平台启动 `bin/` 里的 foxterm。第一次用到终端时宿主启动它；宿主关闭或插件停用时停掉，开着的终端随之结束。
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
