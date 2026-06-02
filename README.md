# agent-calling

`agent-calling` 是一个 Codex MCP 服务，用于把 Codex 生成的任务方案桥接给 Claude Code 执行。Codex 启动时会启动 MCP 服务，关闭时自动销毁；Claude 执行 workspace 固定为当前项目的 `.agents/calling`，运行数据和日志统一写入 `.agents/calling/logs`。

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

- workspace：`<projectRoot>/.agents/calling`
- 日志根目录：`<projectRoot>/.agents/calling/logs`
- MCP 日志：`<projectRoot>/.agents/calling/logs/mcp.log`
- bridge 日志：`<projectRoot>/.agents/calling/logs/bridge.log`
- run 数据：`<projectRoot>/.agents/calling/logs/runs/<runId>/`

不会生成 `<projectRoot>/.agents/calling/.tmp/agent-bridge`。

## MCP 工具

- `claude_bridge_health`：检查 Claude Bridge 状态、workspace、日志目录和 Claude 命令可用性。
- `claude_bridge_submit`：提交 `planText` 或 `planPath`，返回 `runId` 和 run 文件路径。
- `claude_bridge_wait`：等待指定 `runId` 到达 `completed`、`failed` 或 `blocked`。
- `claude_bridge_read`：读取指定 run 的状态和完成摘要。
- `claude_bridge_run`：提交、执行、读取一体化。

Claude 执行命令会动态追加当前项目根目录：

```text
claude -p --output-format stream-json --verbose --include-partial-messages --permission-mode default --add-dir <projectRoot>
```

## 开发验证

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'; python tests/claude_bridge_tests.py
```

```powershell
$env:PYTHONDONTWRITEBYTECODE='1'; python -c "import ast, pathlib; files=[pathlib.Path(p) for p in ['tools/claude_bridge/common.py','tools/claude_bridge/submit_task.py','tools/claude_bridge/wait_task.py','tools/claude_bridge/read_run.py','tools/claude_bridge/start_worker.py','python/common.py','python/start_worker.py','tests/claude_bridge_tests.py']]; [ast.parse(f.read_text(encoding='utf-8'), filename=str(f)) for f in files]; print('syntax ast parse passed')"
```