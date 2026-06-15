from __future__ import annotations
import base64
from datetime import datetime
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
    task_file,
    worker_available,
    worker_file,
    write_json,
    write_text,
)

TERMINAL_STATES = {"completed", "failed", "blocked"}
WORKER_HEARTBEAT_TIMEOUT_SECONDS = 30
MCP_OPEN_NEW_WINDOW = False


def parse_bool(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise argparse.ArgumentTypeError("expected one of: true, false")



def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run a Claude worker or Claude Bridge MCP server.")
    parser.add_argument("--workspace", default=".", help="Workspace root for legacy worker mode.")
    parser.add_argument("--bridge-root", help="Bridge runtime directory for legacy worker mode.")
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    parser.add_argument(
        "--once", action="store_true", help="Process at most one queued task and exit in legacy worker mode."
    )
    parser.add_argument("--run-id", help="Process only this run id in legacy worker mode and then exit.")
    parser.add_argument("--mcp", action="store_true", help="Run as an MCP stdio server managed by Codex.")
    parser.add_argument(
        "--window",
        type=parse_bool,
        default=None,
        help="Whether claude_bridge_run opens a new worker window in MCP mode. Defaults to false.",
    )
    return parser


def append_log(path: Path, message: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="") as handle:
        handle.write(f"{now_iso()} {message}\n")


def project_root_from_args(arguments: dict[str, Any] | None = None) -> Path:
    if arguments and arguments.get("projectRoot"):
        return as_path(str(arguments["projectRoot"]))
    return Path.cwd().resolve()


def validate_task_name(value: Any) -> str:
    task_name = str(value).strip()
    if not task_name:
        raise ValueError("taskName 不能为空")
    invalid_chars = set('<>:"/\\|?*')
    if any(char in invalid_chars or ord(char) < 32 for char in task_name):
        raise ValueError("taskName 包含非法文件名字符")
    return task_name


def build_task_id(task_name: str) -> str:
    return f"{datetime.now().strftime('%Y-%m-%d')}-{task_name}"


def resolve_run_id(arguments: dict[str, Any], project_root: Path, bridge_root: Path) -> str:
    if arguments.get("runId"):
        return str(arguments["runId"])
    if arguments.get("taskName") is None:
        raise ValueError("claude_bridge_submit requires taskName")
    base_run_id = build_task_id(validate_task_name(arguments["taskName"]))
    run_id = base_run_id
    sequence = 2
    while task_file(bridge_root, run_id).exists() or mcp_run_dir(project_root, run_id).exists():
        run_id = f"{base_run_id}-{sequence}"
        sequence += 1
    return run_id


def status_value(status: dict[str, Any]) -> Any:
    return status.get("status")


def normalize_status_changes(changes: dict[str, Any]) -> dict[str, Any]:
    if "status" in changes and "state" not in changes:
        changes["state"] = changes["status"]
    elif "state" in changes and "status" not in changes:
        changes["status"] = changes["state"]
    return changes


def calling_workspace(project_root: Path) -> Path:
    return project_root / "docs" / "agent-calling"


def logs_root(project_root: Path) -> Path:
    return calling_workspace(project_root)


def mcp_run_dir(project_root: Path, run_id: str) -> Path:
    return logs_root(project_root) / "tasks" / run_id


def mcp_status_path(project_root: Path, run_id: str) -> Path:
    return mcp_run_dir(project_root, run_id) / "status.json"


def ensure_mcp_dirs(project_root: Path) -> None:
    ensure_bridge_dirs(logs_root(project_root))


def tool_result(data: dict[str, Any] | str, is_error: bool = False) -> dict[str, Any]:
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False, indent=2)
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def find_windows_terminal() -> str | None:
    configured = os.environ.get("AGENT_CALLING_TERMINAL")
    if configured and Path(configured).exists():
        return configured
    terminal = shutil.which("wt")
    if terminal:
        return terminal
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            default_path = Path(local_app_data) / "Microsoft" / "WindowsApps" / "wt.exe"
            if default_path.exists():
                return str(default_path)
    return None


def find_powershell7() -> str | None:
    configured = os.environ.get("AGENT_CALLING_PWSH")
    if configured and Path(configured).exists():
        return configured
    pwsh = shutil.which("pwsh")
    if pwsh:
        return pwsh
    if os.name == "nt":
        default_path = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "PowerShell" / "7" / "pwsh.exe"
        if default_path.exists():
            return str(default_path)
    return None


def find_windows_powershell() -> str | None:
    configured = os.environ.get("AGENT_CALLING_POWERSHELL")
    if configured and Path(configured).exists():
        return configured
    powershell = shutil.which("powershell")
    if powershell:
        return powershell
    if os.name == "nt":
        system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        default_path = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if default_path.exists():
            return str(default_path)
    return None


def select_worker_launcher() -> dict[str, str] | None:
    terminal = find_windows_terminal()
    pwsh = find_powershell7()
    windows_powershell = find_windows_powershell()
    if terminal:
        shell = pwsh or windows_powershell
        if shell:
            return {"type": "windowsTerminal", "launcherPath": terminal, "powershellPath": shell}
    if pwsh:
        return {"type": "powershell7", "launcherPath": pwsh, "powershellPath": pwsh}
    if windows_powershell:
        return {"type": "windowsPowerShell", "launcherPath": windows_powershell, "powershellPath": windows_powershell}
    return None


def require_worker_launcher() -> dict[str, str]:
    launcher = select_worker_launcher()
    if not launcher:
        raise RuntimeError("未找到 Windows Terminal、PowerShell 7 pwsh 或 Windows PowerShell powershell。")
    return launcher


def ps_single_quote(value: str | Path) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def build_worker_window_script(project_root: Path, bridge_root: Path, run_id: str) -> str:
    worker_script = Path(__file__).resolve()
    python_executable = Path(sys.executable).resolve()
    title = f"Claude Bridge Worker - {project_root.name}"
    return "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            f"$Host.UI.RawUI.WindowTitle = {ps_single_quote(title)}",
            "Write-Host 'Claude Bridge Worker started.'",
            f"Write-Host ('ProjectRoot: ' + {ps_single_quote(project_root)})",
            f"Write-Host ('BridgeRoot: ' + {ps_single_quote(bridge_root)})",
            f"& {ps_single_quote(python_executable)} {ps_single_quote(worker_script)} --workspace {ps_single_quote(project_root)} --bridge-root {ps_single_quote(bridge_root)} --once --run-id {ps_single_quote(run_id)}",
            "$code = $LASTEXITCODE",
            "Write-Host ('Claude Bridge Worker exited with code ' + $code)",
            "",
        ]
    )


def encode_powershell_command(script: str) -> str:
    return base64.b64encode(script.encode("utf-16le")).decode("ascii")


def worker_creation_flags() -> int:
    if os.name == "nt":
        return subprocess.CREATE_NEW_CONSOLE
    return 0


def ensure_background_worker(project_root: Path, run_id: str) -> dict[str, Any]:
    ensure_mcp_dirs(project_root)
    bridge_root = logs_root(project_root)
    current_run_dir = mcp_run_dir(project_root, run_id)
    current_run_dir.mkdir(parents=True, exist_ok=True)
    stdout_path = current_run_dir / "worker.stdout.log"
    stderr_path = current_run_dir / "worker.stderr.log"
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--workspace",
        str(project_root),
        "--bridge-root",
        str(bridge_root),
        "--once",
        "--run-id",
        run_id,
    ]
    stdout_file = stdout_path.open("ab")
    stderr_file = stderr_path.open("ab")
    try:
        process = subprocess.Popen(command, cwd=str(project_root), stdout=stdout_file, stderr=stderr_file)
    finally:
        stdout_file.close()
        stderr_file.close()
    append_log(logs_root(project_root) / "bridge.log", "started background worker")
    return {
        "opened": False,
        "available": False,
        "pid": process.pid,
        "state": "starting",
        "runId": run_id,
        "bridgeRoot": str(bridge_root.resolve()),
        "powershellPath": None,
        "launcherType": "background",
        "launcherPath": str(Path(sys.executable).resolve()),
        "launchMode": "backgroundWorker",
        "stdoutPath": str(stdout_path.resolve()),
        "stderrPath": str(stderr_path.resolve()),
    }


def ensure_worker(project_root: Path, run_id: str) -> dict[str, Any]:
    if MCP_OPEN_NEW_WINDOW:
        return ensure_visible_worker(project_root, run_id)
    return ensure_background_worker(project_root, run_id)


def ensure_visible_worker(project_root: Path, run_id: str) -> dict[str, Any]:
    ensure_mcp_dirs(project_root)
    bridge_root = logs_root(project_root)
    launcher = require_worker_launcher()
    title = f"Claude Bridge Worker - {project_root.name}"
    encoded_command = encode_powershell_command(build_worker_window_script(project_root, bridge_root, run_id))
    shell_args = [launcher["powershellPath"], "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded_command]
    if launcher["type"] == "windowsTerminal":
        command = [launcher["launcherPath"], "new-tab", "--title", title, *shell_args]
        creation_flags = 0
    else:
        command = shell_args
        creation_flags = worker_creation_flags()
    process = subprocess.Popen(
        command,
        cwd=str(project_root),
        creationflags=creation_flags,
    )
    append_log(logs_root(project_root) / "bridge.log", f"opened visible worker window via {launcher['type']}")
    return {
        "opened": True,
        "available": False,
        "pid": None,
        "state": "starting",
        "runId": run_id,
        "bridgeRoot": str(bridge_root.resolve()),
        "powershellPath": launcher["powershellPath"],
        "launcherType": launcher["type"],
        "launcherPath": launcher["launcherPath"],
        "launchMode": "encodedCommand",
    }


def mcp_health(arguments: dict[str, Any]) -> dict[str, Any]:
    project_root = project_root_from_args(arguments)
    ensure_mcp_dirs(project_root)
    bridge_root = logs_root(project_root)
    worker = load_worker(bridge_root)
    terminal = find_windows_terminal()
    pwsh = find_powershell7()
    windows_powershell = find_windows_powershell()
    preferred = select_worker_launcher()
    health = {
        "projectRoot": str(project_root),
        "workspace": str(calling_workspace(project_root).resolve()),
        "logsRoot": str(bridge_root.resolve()),
        "mcpPid": os.getpid(),
        "workerAvailable": worker_available(worker, WORKER_HEARTBEAT_TIMEOUT_SECONDS),
        "workerPid": worker.get("pid") if worker else None,
        "workerState": worker.get("state") if worker else None,
        "window": MCP_OPEN_NEW_WINDOW,
        "bridgeRoot": str(bridge_root.resolve()),
        "terminalAvailable": terminal is not None,
        "terminalPath": terminal,
        "powershell7Available": pwsh is not None,
        "powershell7Path": pwsh,
        "windowsPowerShellAvailable": windows_powershell is not None,
        "windowsPowerShellPath": windows_powershell,
        "preferredLauncherType": preferred.get("type") if preferred else None,
        "preferredLauncherPath": preferred.get("launcherPath") if preferred else None,
        "claudeAvailable": shutil.which("claude") is not None,
        "mcpLogPath": str((bridge_root / "mcp.log").resolve()),
        "bridgeLogPath": str((bridge_root / "bridge.log").resolve()),
    }
    append_log(bridge_root / "mcp.log", "health checked")
    return health


def mcp_submit(arguments: dict[str, Any]) -> dict[str, Any]:
    project_root = project_root_from_args(arguments)
    ensure_mcp_dirs(project_root)
    bridge_root = logs_root(project_root)
    run_id = resolve_run_id(arguments, project_root, bridge_root)
    current_run_dir = mcp_run_dir(project_root, run_id)
    current_task_file = task_file(bridge_root, run_id)
    if current_task_file.exists() or current_run_dir.exists():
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
        "status": "queued",
        "state": "queued",
        "exitCode": None,
        "createdAt": now_iso(),
        "updatedAt": now_iso(),
        "projectRoot": str(project_root),
        "workspace": str(calling_workspace(project_root).resolve()),
        "bridgeRoot": str(bridge_root.resolve()),
        "planPath": str(plan_file.resolve()),
        "statusPath": str(status_path.resolve()),
        "completionPath": str(completion_path.resolve()),
        "logPath": str(stream_path.resolve()),
        "runDir": str(current_run_dir.resolve()),
    }
    task = {
        "runId": run_id,
        "workspace": str(project_root),
        "bridgeRoot": str(bridge_root),
        "runDir": str(current_run_dir),
        "planPath": str(plan_file),
        "createdAt": now_iso(),
    }
    write_json(status_path, status)
    write_json(current_task_file, task)
    append_log(bridge_root / "bridge.log", f"submitted runId={run_id}")
    return status


def mcp_run(arguments: dict[str, Any]) -> dict[str, Any]:
    submitted = mcp_submit(arguments)
    run_id = str(submitted["runId"])
    project_root = Path(submitted["projectRoot"])
    timeout_seconds = float(arguments.get("timeoutSeconds", 10800))
    poll_seconds = float(arguments.get("pollSeconds", 1))
    worker = ensure_worker(project_root, run_id)
    status = wait_mcp_terminal_status(project_root, run_id, timeout_seconds, poll_seconds)
    completion = read_mcp_completion(status)
    return {"status": status, "worker": worker, "completion": completion}


def build_prompt(plan_text: str) -> str:
    return "\n".join(
        [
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
        ]
    )


def claude_command(project_root: Path) -> list[str]:
    return [
        require_claude_on_path(),
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--include-partial-messages",
        "--permission-mode",
        "bypassPermissions",
        "--add-dir",
        str(project_root),
    ]


def event_text(event: Any) -> str:
    if not isinstance(event, dict):
        return ""
    value = event.get("result") or event.get("text")
    if isinstance(value, str):
        return value.strip()
    content = event.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"].strip())
        return "\n".join(part for part in parts if part).strip()
    message = event.get("message")
    if isinstance(message, dict):
        return event_text(message)
    return ""


def line_display_text(line: str) -> str:
    try:
        event = json.loads(line)
    except Exception:
        return line.rstrip()
    return event_text(event)


def extract_result_text(log_path: Path) -> str:
    result_parts: list[str] = []
    if not log_path.exists():
        return ""
    for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except Exception:
            continue
        text = event_text(event)
        if text:
            result_parts.append(text)
    return "\n\n".join(result_parts).strip()


def update_mcp_status(project_root: Path, run_id: str, **changes: Any) -> dict[str, Any]:
    path = mcp_status_path(project_root, run_id)
    if not path.exists():
        raise FileNotFoundError(f"未找到执行状态: runId={run_id}")
    status = read_json(path)
    status.update(normalize_status_changes(changes))
    status["updatedAt"] = now_iso()
    write_json(path, status)
    return status


def latest_mcp_status(project_root: Path, run_id: str) -> dict[str, Any]:
    path = mcp_status_path(project_root, run_id)
    if not path.exists():
        raise FileNotFoundError(f"未找到执行状态: runId={run_id}")
    return read_json(path)


def wait_mcp_terminal_status(
    project_root: Path, run_id: str, timeout_seconds: float, poll_seconds: float
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    sleep_seconds = max(0.05, poll_seconds)
    while True:
        status = latest_mcp_status(project_root, run_id)
        if status_value(status) in TERMINAL_STATES:
            return status
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"等待 Claude 执行超时: runId={run_id} timeoutSeconds={timeout_seconds}")
        time.sleep(min(sleep_seconds, remaining))


def read_mcp_completion(status: dict[str, Any]) -> str:
    completion_path = Path(str(status.get("completionPath", "")))
    if completion_path.exists():
        return completion_path.read_text(encoding="utf-8")
    return ""


def write_completion(project_root: Path, run_id: str, state: str, exit_code: int | None, result_text: str) -> None:
    log_path = mcp_run_dir(project_root, run_id) / "claude.stream.jsonl"
    completion_path = mcp_run_dir(project_root, run_id) / "completion.md"
    completion = "\n".join(
        [
            f"# Claude Run {run_id}",
            "",
            f"state: {state}",
            f"exitCode: {exit_code}",
            f"logPath: {log_path}",
            "",
            "## Claude Result",
            result_text,
            "",
        ]
    )
    write_text(completion_path, completion)



def mcp_tools() -> list[dict[str, Any]]:
    text_or_path = {
        "type": "object",
        "properties": {
            "projectRoot": {"type": "string"},
            "planText": {"type": "string"},
            "planPath": {"type": "string"},
            "runId": {"type": "string"},
            "taskName": {"type": "string"},
            "timeoutSeconds": {"type": "number"},
            "pollSeconds": {"type": "number"},
        },
    }
    return [
        {
            "name": "claude_bridge_submit",
            "description": "Submit a Codex plan to the independent Claude worker queue.",
            "inputSchema": text_or_path,
        },
        {
            "name": "claude_bridge_run",
            "description": "Submit a Codex plan and run Claude through a worker, using a background worker by default.",
            "inputSchema": text_or_path,
        },
        {
            "name": "claude_bridge_health",
            "description": "Inspect Claude Bridge MCP health.",
            "inputSchema": {"type": "object", "properties": {"projectRoot": {"type": "string"}}},
        },
    ]


def handle_tool_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "claude_bridge_submit":
        return tool_result(mcp_submit(arguments))
    if name == "claude_bridge_run":
        try:
            return tool_result(mcp_run(arguments))
        except TimeoutError as exc:
            return tool_result(str(exc), is_error=True)
    if name == "claude_bridge_health":
        return tool_result(mcp_health(arguments))
    raise ValueError(f"unknown tool: {name}")


def send_json_message(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def send_response(request_id: Any, result: dict[str, Any]) -> None:
    send_json_message({"jsonrpc": "2.0", "id": request_id, "result": result})


def send_error(request_id: Any, code: int, message: str) -> None:
    send_json_message({"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}})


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
                send_response(
                    request_id,
                    {
                        "protocolVersion": params.get("protocolVersion", "2024-11-05"),
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "agent-calling", "version": "0.1.0"},
                    },
                )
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


def find_next_task(bridge_root: Path, run_id: str | None = None) -> dict | None:
    tasks_dir = bridge_root / "tasks"
    task_paths = [task_file(bridge_root, run_id)] if run_id else sorted(tasks_dir.glob("*/task.json"), key=lambda p: p.stat().st_mtime)
    for path in task_paths:
        if not path.exists():
            continue
        try:
            task = read_json(path)
            run_id = str(task.get("runId", ""))
            if not run_id:
                continue
            path_status = status_file(bridge_root, run_id)
            if not path_status.exists():
                continue
            status = read_json(path_status)
            if status.get("status") == "queued" or ("status" not in status and status.get("state") == "queued"):
                return task
        except Exception as exc:
            print(f"跳过无法读取的任务文件: {path} cause={exc}", flush=True)
    return None


def update_status(bridge_root: Path, run_id: str, **changes) -> dict:
    path = status_file(bridge_root, run_id)
    status = read_json(path) if path.exists() else {"runId": run_id}
    status.update(normalize_status_changes(changes))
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
    update_status(
        bridge_root,
        run_id,
        status="running",
        startedAt=now_iso(),
        logPath=str(log_path),
        completionPath=str(completion_path),
    )
    plan_text = plan_path.read_text(encoding="utf-8")
    prompt = build_prompt(plan_text)
    command = claude_command(workspace)
    print(f"开始 Claude 执行: runId={run_id}", flush=True)
    print(f"工作目录: {workspace}", flush=True)
    print(f"日志文件: {log_path}", flush=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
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
        for output_line in process.stdout:
            display_text = line_display_text(output_line)
            if display_text:
                print(display_text, flush=True)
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
    completion = "\n".join(
        [
            f"# Claude Run {run_id}",
            "",
            f"state: {state}",
            f"exitCode: {exit_code}",
            f"logPath: {log_path}",
            "",
            "## Claude Result",
            result_text,
            "",
        ]
    )
    write_text(completion_path, completion)
    update_status(
        bridge_root,
        run_id,
        status=state,
        exitCode=exit_code,
        completedAt=now_iso(),
        completionPath=str(completion_path),
        logPath=str(log_path),
    )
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
        if args.run_id:
            register_worker(bridge_root, workspace, "idle", None)
            task = find_next_task(bridge_root, args.run_id)
            if task:
                return process_task(task, bridge_root)
            current_status = status_file(bridge_root, args.run_id)
            if current_status.exists():
                status = read_json(current_status)
                state = status.get("status") or status.get("state")
                if state in TERMINAL_STATES:
                    print(f"指定任务已是终态: runId={args.run_id} state={state}", flush=True)
                    return 0 if state == "completed" else 2
            print(f"没有待执行任务: runId={args.run_id}", flush=True)
            return 2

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
    global MCP_OPEN_NEW_WINDOW
    args = build_parser().parse_args()
    if args.window is not None:
        MCP_OPEN_NEW_WINDOW = args.window
    if args.mcp:
        return run_mcp_server()
    return run_legacy_worker(args)


if __name__ == "__main__":
    raise SystemExit(main())
