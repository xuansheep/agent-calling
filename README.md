# agent-calling

`agent-calling` 是一个 Codex MCP 服务，用于把 Codex 生成的任务方案桥接给 Claude Code 执行。Codex 启动时会启动 MCP 服务，关闭时自动销毁；Claude 执行 workspace 固定为当前项目根目录，运行数据和日志统一写入项目根目录的 `docs/agent-calling`。

## config.toml 配置

推荐使用 `npx` 启动，不依赖本地源码路径。配置位置通常是 `~/.codex/config.toml`。

```toml
[mcp_servers.agent-calling]
command = "npx"
args = [
  "-y",
  "agent-calling",
  "mcp"
]
startup_timeout_sec = 20
tool_timeout_sec = 3600
```

默认情况下，`claude_bridge_run` 使用后台 worker，不打开新窗口。如需打开可见 worker 窗口，可在 `args` 中追加启动参数：

```toml
[mcp_servers.agent-calling]
command = "npx"
args = [
  "-y",
  "agent-calling",
  "mcp",
  "--window",
  "true"
]
startup_timeout_sec = 20
tool_timeout_sec = 3600
```

## 本地源码配置

本地开发或调试时，可以让 Codex MCP 直接指向当前仓库文件。Windows 路径建议使用正斜杠，或在 TOML 字符串中转义反斜杠。

```toml
[mcp_servers.agent-calling]
command = "python"
args = [
  "agent-calling/tools/claude_bridge/start_worker.py",
  "--mcp",
  "--window",
  "true"
]
startup_timeout_sec = 20
tool_timeout_sec = 3600
```

如果希望调试 npm 包内文件，也可以把脚本路径替换为本仓库的 `python/start_worker.py`。

## npm 包入口

npm 包暴露命令：

```powershell
npx -y agent-calling mcp
```

包内入口为 `bin/agent-calling.js`，它会启动包内 Python MCP 服务：

```text
python <packageRoot>/python/start_worker.py --mcp
```

因此目标机器仍需要能执行：

```powershell
python --version
claude --version
```

## 工作目录和日志

MCP 模式默认以 Codex 启动时的当前目录作为项目根目录。每次调用工具时也可以传入 `projectRoot` 覆盖。

- workspace：`<projectRoot>/docs/agent-calling`
- 日志根目录：`<projectRoot>/docs/agent-calling`
- MCP 日志：`<projectRoot>/docs/agent-calling/mcp.log`
- bridge 日志：`<projectRoot>/docs/agent-calling/bridge.log`
- task 数据：`<projectRoot>/docs/agent-calling/tasks/<taskId>/`

不会生成 `<projectRoot>/.agents/calling` 或 `<projectRoot>/.tmp/agent-bridge`。

## MCP 工具

- `claude_bridge_health`：检查 Claude Bridge 状态、workspace、日志目录、`window` 配置、Windows Terminal、PowerShell7、Windows PowerShell、独立 worker 和 Claude 命令可用性。
- `claude_bridge_submit`：提交 `planText` 或 `planPath` 到独立 worker 队列，返回 `runId` 和 task 文件路径；不会主动打开窗口。
- `claude_bridge_run`：提交任务并启动 worker。默认使用后台 worker；配置 `--window true` 后按 Windows Terminal -> PowerShell7 -> Windows PowerShell 的顺序打开可见 worker 窗口，worker stdout/stderr 写入本次 task 目录，MCP 调用等待本地状态进入终态后返回 `{ status, worker, completion }`。

`claude_bridge_submit` 和 `claude_bridge_run` 推荐传入 `taskName`。任务 ID 按本地日期生成：

```text
yyyy-MM-dd-任务简写
```

同一天相同 `taskName` 会自动追加序号，例如 `yyyy-MM-dd-任务简写-2`。`taskName` 允许中文、英文、数字、空格、下划线和短横线，禁止路径分隔符和 Windows 非法文件名字符。

推荐调用流程：

```text
claude_bridge_run -> 后台 worker 或可见 worker 窗口执行 Claude -> MCP 调用轮询本地 status.json 的 status 字段到终态 -> 返回 status + worker + completion
```

MCP 服务不再声明 `logging` capability，不发送 `notifications/message` 或 `notifications/progress`，也不提供 `claude_bridge_wait` / `claude_bridge_read` 工具。`claude_bridge_run` 在 Claude 未返回时只读取本地 `status.json` 的 `status` 字段判断是否完成，不读取 Claude 实时输出、worker 日志或 `completion.md`；进入终态后才读取 `completion.md`。

可见 worker 窗口按 `wt.exe`、`pwsh`、`powershell` 的顺序发现启动器。无论使用哪个启动器，最终都通过 `-ExecutionPolicy Bypass -EncodedCommand <base64>` 执行同一个 `start_worker.py --once --run-id <runId>`，不会生成临时 `.ps1` 启动脚本；执行结束后窗口自动关闭。后台 worker 不依赖 Windows Terminal 或 PowerShell 启动器，stdout/stderr 分别写入：

```text
<projectRoot>/docs/agent-calling/tasks/<taskId>/worker.stdout.log
<projectRoot>/docs/agent-calling/tasks/<taskId>/worker.stderr.log
```

bridge root 固定为：

```text
<projectRoot>/docs/agent-calling
```

Claude 执行命令会动态追加当前项目根目录，并使用用户明确要求的高权限模式：

```text
claude -p --output-format stream-json --verbose --include-partial-messages --permission-mode bypassPermissions --add-dir <projectRoot>
```

`bypassPermissions` 会绕过 Claude Code 的权限确认，适合受信任自动化环境；不要在不可信仓库或不可信 plan 上使用。

## 开发验证

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'; python -B tests/claude_bridge_tests.py
```

```powershell
python -B -c "import ast, pathlib; files=[pathlib.Path(p) for p in ['tools/claude_bridge/common.py','tools/claude_bridge/submit_task.py','tools/claude_bridge/read_run.py','tools/claude_bridge/start_worker.py','python/common.py','python/start_worker.py','tests/claude_bridge_tests.py']]; [ast.parse(f.read_text(encoding='utf-8'), filename=str(f)) for f in files]; print('syntax ast parse passed')"
```
