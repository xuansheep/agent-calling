from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from common import (
    as_path,
    default_bridge_root,
    ensure_bridge_dirs,
    load_worker,
    now_iso,
    read_json,
    require_claude_on_path,
    run_dir,
    status_file,
    worker_file,
    write_json,
    write_text,
)

TERMINAL_STATES = {"completed", "failed", "blocked"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a Claude worker or Claude Bridge MCP server.")
    parser.add_argument("--workspace", default=".", help="Workspace root for legacy worker mode.")
    parser.add_argument("--bridge-root", help="Bridge runtime directory for legacy worker mode.")
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    parser.add_argument("--once", action="store_true", help="Process at most one queued task and exit in legacy worker mode.")
    parser.add_argument("--mcp", action="store_true", help="Run as an MCP stdio server managed by Codex.")
    return parser


def append_log(path: Path, message: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(f"{now_iso()} {message}\n")


def project_root_from_args(arguments: dict[str, Any] | None = None) -> Path:
    if arguments and arguments.get("projectRoot"):
        return as_path(str(arguments["projectRoot"]))
    return Path.cwd().resolve()


def calling_workspace(project_root: Path) -> Path:
    return project_root / ".agents" / "calling"


def logs_root(project_root: Path) -> Path:
    return calling_workspace(project_root) / "logs"


def mcp_run_dir(project_root: Path, run_id: str) -> Path:
    return logs_root(project_root) / "runs" / run_id


def mcp_status_path(project_root: Path, run_id: str) -> Path:
    return mcp_run_dir(project_root, run_id) / "status.json"


def ensure_mcp_dirs(project_root: Path) -> None:
    calling_workspace(project_root).mkdir(parents=True, exist_ok=True)
    logs_root(project_root).mkdir(parents=True, exist_ok=True)
    (logs_root(project_root) / "runs").mkdir(parents=True, exist_ok=True)


def tool_result(data: dict[str, Any] | str, is_error: bool = False) -> dict[str, Any]:
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def mcp_health(arguments: dict[str, Any]) -> dict[str, Any]:
    project_root = project_root_from_args(arguments)
    ensure_mcp_dirs(project_root)
    health = {
        "projectRoot": str(project_root),
        "workspace": str(calling_workspace(project_root).resolve()),
        "logsRoot": str(logs_root(project_root).resolve()),
        "mcpPid": os.getpid(),
        "claudeAvailable": shutil.which("claude") is not None,
        "mcpLogPath": str((logs_root(project_root) / "mcp.log").resolve()),
        "bridgeLogPath": str((logs_root(project_root) / "bridge.log").resolve()),
    }
    append_log(logs_root(project_root) / "mcp.log", "health checked")
    return health


def mcp_submit(arguments: dict[str, Any]) -> dict[str, Any]:
    project_root = project_root_from_args(arguments)
    ensure_mcp_dirs(project_root)
    run_id = str(arguments.get("runId") or f"run-{uuid.uuid4()}")
    current_run_dir = mcp_run_dir(project_root, run_id)
    if current_run_dir.exists():
        raise ValueError(f"runId 已存在，避免覆盖已有执行记录: {run_id}")
    current_run_dir.mkdir(parents=True, exist_ok=True)

    if arguments.get("planText") is not None:
        plan_text = str(arguments["planText"])
    elif arguments.get("planPath"):
        plan_path = Path(str(arguments["planPath"]))
        if not plan_path.is_absolute():
            plan_path = project_root / plan_path
        plan_text = plan_path.read_text(encoding="utf-8")
    else:
        raise ValueError("claude_bridge_submit requires planText or planPath")

    plan_file = current_run_dir / "plan.md"
    status_path = current_run_dir / "status.json"
    completion_path = current_run_dir / "completion.md"
    stream_path = current_run_dir / "claude.stream.jsonl"
    write_text(plan_file, plan_text)
    status = {
        "runId": run_id,
        "state": "queued",
        "exitCode": None,
        "createdAt": now_iso(),
        "updatedAt": now_iso(),
        "projectRoot": str(project_root),
        "workspace": str(calling_workspace(project_root).resolve()),
        "planPath": str(plan_file.resolve()),
        "statusPath": str(status_path.resolve()),
        "completionPath": str(completion_path.resolve()),
        "logPath": str(stream_path.resolve()),
        "runDir": str(current_run_dir.resolve()),
    }
    write_json(status_path, status)
    append_log(logs_root(project_root) / "bridge.log", f"submitted runId={run_id}")
    return status


def build_prompt(plan_text: str) -> str:
    return "\n".join([
        "你是 Claude Code 执行代理，由 Codex 生成方案并交给你执行。",
        "必须在当前仓库内执行方案，保持变更聚焦，不要扩大范围。",
        "执行期间可正常使用 Claude Code 原生工具；遇到权限、依赖或需求不清时明确标记阻塞。",
        "完成后请在最终回答中包含：变更摘要、修改文件、执行过的验证命令、未完成项或阻塞项。",
        "如果无法继续，请在最终回答开头写 BLOCKED，并说明具体阻塞原因。",
        "",
        "任务方案如下：",
        "----- PLAN START -----",
        plan_text,
        "----- PLAN END -----",
    ])


def extract_result_text(log_path: Path) -> str:
    result_parts: list[str] = []
    if not log_path.exists():
        return ""
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except Exception:
            continue
        if isinstance(event, dict):
            value = event.get("result") or event.get("content") or event.get("text")
            if isinstance(value, str) and value.strip():
                result_parts.append(value.strip())
    return "\n\n".join(result_parts).strip()


def update_mcp_status(project_root: Path, run_id: str, **changes: Any) -> dict[str, Any]:
    path = mcp_status_path(project_root, run_id)
    if not path.exists():
        raise FileNotFoundError(f"未找到执行状态: runId={run_id}")
    status = read_json(path)
    status.update(changes)
    status["updatedAt"] = now_iso()
    write_json(path, status)
    return status


def execute_mcp_run(project_root: Path, run_id: str) -> dict[str, Any]:
    status = read_json(mcp_status_path(project_root, run_id))
    if status.get("state") in TERMINAL_STATES:
        return status

    workspace = calling_workspace(project_root)
    current_run_dir = mcp_run_dir(project_root, run_id)
    plan_path = current_run_dir / "plan.md"
    log_path = current_run_dir / "claude.stream.jsonl"
    completion_path = current_run_dir / "completion.md"
    update_mcp_status(project_root, run_id, state="running", startedAt=now_iso())
    append_log(logs_root(project_root) / "bridge.log", f"running runId={run_id}")

    plan_text = plan_path.read_text(encoding="utf-8")
    prompt = build_prompt(plan_text)
    command = [
        require_claude_on_path(),
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--permission-mode",
        "default",
        "--add-dir",
        str(project_root),
    ]

    exit_code = 1
    with log_path.open("a", encoding="utf-8", newline="") as log_file:
        process = subprocess.Popen(
            command,
            cwd=workspace,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
        )
        assert process.stdin is not None
        assert process.stdout is not None
        process.stdin.write(prompt)
        process.stdin.close()
        for line in process.stdout:
            log_file.write(line)
            log_file.flush()
        exit_code = process.wait()

    result_text = extract_result_text(log_path)
    if not result_text:
        result_text = "Claude 未输出可解析的 result 字段，请查看 claude.stream.jsonl。"
    state = "completed" if exit_code == 0 else "failed"
    if exit_code == 0 and result_text.lstrip().lower().startswith("blocked"):
        state = "blocked"

    completion = "\n".join([
        f"# Claude Run {run_id}",
        "",
        f"state: {state}",
        f"exitCode: {exit_code}",
        f"logPath: {log_path}",
        "",
        "## Claude Result",
        result_text,
        "",
    ])
    write_text(completion_path, completion)
    status = update_mcp_status(
        project_root,
        run_id,
        state=state,
        exitCode=exit_code,
        completedAt=now_iso(),
    )
    append_log(logs_root(project_root) / "bridge.log", f"finished runId={run_id} state={state} exitCode={exit_code}")
    return status


def mcp_wait(arguments: dict[str, Any]) -> dict[str, Any]:
    project_root = project_root_from_args(arguments)
    run_id = str(arguments["runId"])
    timeout_seconds = float(arguments.get("timeoutSeconds", 10800))
    poll_seconds = float(arguments.get("pollSeconds", 1))
    deadline = time.time() + timeout_seconds
    while time.time() <= deadline:
        status_path = mcp_status_path(project_root, run_id)
        if status_path.exists():
            status = read_json(status_path)
            if status.get("state") == "queued":
                return execute_mcp_run(project_root, run_id)
            if status.get("state") in TERMINAL_STATES:
                return status
        time.sleep(max(0.2, poll_seconds))
    raise TimeoutError(f"等待 Claude 执行超时: runId={run_id} timeoutSeconds={timeout_seconds}")


def mcp_read(arguments: dict[str, Any]) -> dict[str, Any]:
    project_root = project_root_from_args(arguments)
    run_id = str(arguments["runId"])
    status_path = mcp_status_path(project_root, run_id)
    if not status_path.exists():
        raise FileNotFoundError(f"未找到执行状态: runId={run_id}")
    status = read_json(status_path)
    completion_path = Path(str(status.get("completionPath", "")))
    completion = completion_path.read_text(encoding="utf-8") if completion_path.exists() else ""
    return {"status": status, "completion": completion}


def mcp_run(arguments: dict[str, Any]) -> dict[str, Any]:
    submitted = mcp_submit(arguments)
    run_id = submitted["runId"]
    project_root = Path(submitted["projectRoot"])
    status = execute_mcp_run(project_root, run_id)
    completion = mcp_read({"projectRoot": str(project_root), "runId": run_id})["completion"]
    return {"status": status, "completion": completion}


def mcp_tools() -> list[dict[str, Any]]:
    text_or_path = {
        "type": "object",
        "properties": {
            "projectRoot": {"type": "string"},
            "planText": {"type": "string"},
            "planPath": {"type": "string"},
            "runId": {"type": "string"},
        },
    }
    run_id_schema = {
        "type": "object",
        "properties": {
            "projectRoot": {"type": "string"},
            "runId": {"type": "string"},
            "timeoutSeconds": {"type": "number"},
            "pollSeconds": {"type": "number"},
        },
        "required": ["runId"],
    }
    return [
        {"name": "claude_bridge_submit", "description": "Submit a Codex plan to Claude Code.", "inputSchema": text_or_path},
        {"name": "claude_bridge_wait", "description": "Wait for a submitted Claude run.", "inputSchema": run_id_schema},
        {"name": "claude_bridge_read", "description": "Read a Claude run status and completion.", "inputSchema": {"type": "object", "properties": {"projectRoot": {"type": "string"}, "runId": {"type": "string"}}, "required": ["runId"]}},
        {"name": "claude_bridge_run", "description": "Submit, execute, and read a Claude run.", "inputSchema": text_or_path},
        {"name": "claude_bridge_health", "description": "Inspect Claude Bridge MCP health.", "inputSchema": {"type": "object", "properties": {"projectRoot": {"type": "string"}}}},
    ]


def handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "claude_bridge_submit":
        return tool_result(mcp_submit(arguments))
    if name == "claude_bridge_wait":
        return tool_result(mcp_wait(arguments))
    if name == "claude_bridge_read":
        return tool_result(mcp_read(arguments))
    if name == "claude_bridge_run":
        return tool_result(mcp_run(arguments))
    if name == "claude_bridge_health":
        return tool_result(mcp_health(arguments))
    raise ValueError(f"unknown tool: {name}")


def send_response(request_id: Any, result: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def send_error(request_id: Any, code: int, message: str) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def run_mcp_server() -> int:
    default_root = Path.cwd().resolve()
    ensure_mcp_dirs(default_root)
    append_log(logs_root(default_root) / "mcp.log", "mcp server started")
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
            request_id = message.get("id")
            method = message.get("method")
            params = message.get("params") or {}
            if request_id is None:
                continue
            if method == "initialize":
                send_response(request_id, {"protocolVersion": params.get("protocolVersion", "2024-11-05"), "capabilities": {"tools": {}}, "serverInfo": {"name": "agent-calling", "version": "0.1.0"}})
            elif method == "tools/list":
                send_response(request_id, {"tools": mcp_tools()})
            elif method == "tools/call":
                tool_name = str(params.get("name", ""))
                arguments = params.get("arguments") or {}
                send_response(request_id, handle_tool_call(tool_name, arguments))
            else:
                send_error(request_id, -32601, f"method not found: {method}")
        except Exception as exc:
            request_id = None
            try:
                request_id = json.loads(line).get("id")
            except Exception:
                pass
            if request_id is not None:
                send_error(request_id, -32000, str(exc))
            else:
                print(f"MCP error: {exc}", file=sys.stderr, flush=True)
    append_log(logs_root(default_root) / "mcp.log", "mcp server stopped")
    return 0


def register_worker(bridge_root: Path, workspace: Path, state: str, current_run_id: str | None = None) -> None:
    existing = load_worker(bridge_root)
    data = {
        "pid": os.getpid(),
        "workspace": str(workspace),
        "bridgeRoot": str(bridge_root),
        "state": state,
        "currentRunId": current_run_id,
        "startedAt": existing.get("startedAt") if existing else now_iso(),
        "heartbeatAt": now_iso(),
    }
    write_json(worker_file(bridge_root), data)


def find_next_task(bridge_root: Path) -> dict | None:
    tasks_dir = bridge_root / "tasks"
    for path in sorted(tasks_dir.glob("*.json"), key=lambda p: p.stat().st_mtime):
        try:
            task = read_json(path)
            run_id = str(task.get("runId", ""))
            if not run_id:
                continue
            path_status = status_file(bridge_root, run_id)
            if not path_status.exists():
                continue
            status = read_json(path_status)
            if status.get("state") == "queued":
                return task
        except Exception as exc:
            print(f"跳过无法读取的任务文件: {path} cause={exc}", flush=True)
    return None


def update_status(bridge_root: Path, run_id: str, **changes) -> dict:
    path = status_file(bridge_root, run_id)
    status = read_json(path) if path.exists() else {"runId": run_id}
    status.update(changes)
    status["updatedAt"] = now_iso()
    write_json(path, status)
    return status


def process_task(task: dict, bridge_root: Path) -> int:
    run_id = str(task["runId"])
    workspace = as_path(task["workspace"])
    current_run_dir = run_dir(bridge_root, run_id)
    plan_path = Path(task["planPath"])
    log_path = current_run_dir / "claude.stream.jsonl"
    completion_path = current_run_dir / "completion.md"

    register_worker(bridge_root, workspace, "running", run_id)
    update_status(bridge_root, run_id, state="running", startedAt=now_iso(), logPath=str(log_path), completionPath=str(completion_path))

    plan_text = plan_path.read_text(encoding="utf-8")
    prompt = build_prompt(plan_text)
    command = [require_claude_on_path(), "-p", "--output-format", "stream-json", "--verbose", "--include-partial-messages", "--permission-mode", "default"]

    print(f"开始 Claude 执行: runId={run_id}", flush=True)
    print(f"工作目录: {workspace}", flush=True)
    print(f"日志文件: {log_path}", flush=True)

    log_path.parent.mkdir(parents=True, exist_ok=True)
    exit_code = 1
    with log_path.open("a", encoding="utf-8", newline="") as log_file:
        process = subprocess.Popen(command, cwd=workspace, text=True, encoding="utf-8", errors="replace", stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=1)
        assert process.stdin is not None
        assert process.stdout is not None
        process.stdin.write(prompt)
        process.stdin.close()
        for output_line in process.stdout:
            print(output_line, end="", flush=True)
            log_file.write(output_line)
            log_file.flush()
            register_worker(bridge_root, workspace, "running", run_id)
        exit_code = process.wait()

    result_text = extract_result_text(log_path)
    if not result_text:
        result_text = "Claude 未输出可解析的 result 字段，请查看 claude.stream.jsonl。"
    state = "completed" if exit_code == 0 else "failed"
    if exit_code == 0 and result_text.lstrip().lower().startswith("blocked"):
        state = "blocked"

    completion = "\n".join([f"# Claude Run {run_id}", "", f"state: {state}", f"exitCode: {exit_code}", f"logPath: {log_path}", "", "## Claude Result", result_text, ""])
    write_text(completion_path, completion)
    update_status(bridge_root, run_id, state=state, exitCode=exit_code, completedAt=now_iso(), completionPath=str(completion_path), logPath=str(log_path))
    register_worker(bridge_root, workspace, "idle", None)
    print(f"Claude 执行结束: runId={run_id} state={state} exitCode={exit_code}", flush=True)
    return 0 if state == "completed" else 2


def run_legacy_worker(args: argparse.Namespace) -> int:
    workspace = as_path(args.workspace)
    bridge_root = as_path(args.bridge_root) if args.bridge_root else default_bridge_root(workspace)
    ensure_bridge_dirs(bridge_root)
    require_claude_on_path()
    register_worker(bridge_root, workspace, "idle", None)
    print("Claude Worker 已启动。保持此 PowerShell 窗口打开，Codex 才能桥接任务。", flush=True)
    print(f"BridgeRoot: {bridge_root}", flush=True)

    try:
        while True:
            register_worker(bridge_root, workspace, "idle", None)
            task = find_next_task(bridge_root)
            if task:
                result = process_task(task, bridge_root)
                if args.once:
                    return result
            elif args.once:
                print("没有待执行任务。", flush=True)
                return 0
            time.sleep(max(0.5, args.poll_seconds))
    except KeyboardInterrupt:
        register_worker(bridge_root, workspace, "stopped", None)
        print("Claude Worker 已停止。", flush=True)
        return 130


def main() -> int:
    args = build_parser().parse_args()
    if args.mcp:
        return run_mcp_server()
    return run_legacy_worker(args)


if __name__ == "__main__":
    raise SystemExit(main())