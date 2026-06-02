import json
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BRIDGE_ROOT = ROOT / ".tmp" / f"agent-bridge-test-py-{uuid.uuid4().hex}"
RUN_ID = "test-run-0001"
PLAN_PATH = BRIDGE_ROOT / "input-plan.md"
START_WORKER = ROOT / "tools" / "claude_bridge" / "start_worker.py"
NODE_BIN = ROOT / "bin" / "agent-calling.js"


def run_cmd(*args):
    return subprocess.run(
        [sys.executable, *args],
        cwd=ROOT,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def write_text(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def assert_true(condition, message):
    if not condition:
        raise AssertionError(message)


def assert_equal(expected, actual, message):
    if expected != actual:
        raise AssertionError(f"{message}: expected={expected!r} actual={actual!r}")


def start_mcp(project_root, command=None):
    project_root.mkdir(parents=True, exist_ok=True)
    if command is None:
        command = [sys.executable, str(START_WORKER), "--mcp"]
    return subprocess.Popen(
        command,
        cwd=project_root,
        text=True,
        encoding="utf-8",
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def rpc(process, method, params=None, request_id=None):
    if request_id is None:
        request_id = str(uuid.uuid4())
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
    process.stdin.flush()
    line = process.stdout.readline()
    assert_true(bool(line), f"MCP process returned no response for {method}")
    response = json.loads(line)
    assert_equal(request_id, response.get("id"), f"MCP response id mismatch for {method}")
    assert_true("error" not in response, f"MCP method {method} returned error: {response}")
    return response["result"]


def stop_mcp(process):
    if process.stdin:
        process.stdin.close()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.terminate()
        process.wait(timeout=5)


def tool_text(result):
    content = result.get("content", [])
    assert_true(content and content[0].get("type") == "text", "tool result must contain text content")
    return content[0].get("text", "")


def tool_json(result):
    return json.loads(tool_text(result))


def test_mcp_initialize_reports_agent_calling():
    project_root = ROOT / ".tmp" / f"mcp-project-name-{uuid.uuid4().hex}"
    process = start_mcp(project_root)
    try:
        result = rpc(process, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}, "init")
        assert_equal("agent-calling", result["serverInfo"]["name"], "MCP server name must be agent-calling")
    finally:
        stop_mcp(process)


def test_node_bin_mcp_entry_initializes():
    project_root = ROOT / ".tmp" / f"mcp-project-node-bin-{uuid.uuid4().hex}"
    process = start_mcp(project_root, ["node", str(NODE_BIN), "mcp"])
    try:
        result = rpc(process, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}, "init")
        assert_equal("agent-calling", result["serverInfo"]["name"], "npx-style bin must start agent-calling MCP")
    finally:
        stop_mcp(process)


def test_mcp_lists_bridge_tools():
    project_root = ROOT / ".tmp" / f"mcp-project-tools-{uuid.uuid4().hex}"
    process = start_mcp(project_root)
    try:
        rpc(process, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}, "init")
        result = rpc(process, "tools/list", {}, "tools")
        names = {tool["name"] for tool in result["tools"]}
        assert_true({"claude_bridge_submit", "claude_bridge_wait", "claude_bridge_read", "claude_bridge_run", "claude_bridge_health"}.issubset(names), "MCP must expose all bridge tools")
    finally:
        stop_mcp(process)


def test_mcp_health_uses_agents_calling_logs_without_tmp_runtime():
    project_root = ROOT / ".tmp" / f"mcp-project-health-{uuid.uuid4().hex}"
    process = start_mcp(project_root)
    try:
        rpc(process, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}, "init")
        result = rpc(process, "tools/call", {"name": "claude_bridge_health", "arguments": {}}, "health")
        health = tool_json(result)
        expected_workspace = project_root / ".agents" / "calling"
        expected_logs = expected_workspace / "logs"
        assert_equal(str(expected_workspace.resolve()), health["workspace"], "MCP workspace must be .agents/calling")
        assert_equal(str(expected_logs.resolve()), health["logsRoot"], "MCP logs root must be .agents/calling/logs")
        assert_true(expected_logs.exists(), "health must create logs root")
        assert_true(not (expected_workspace / ".tmp" / "agent-bridge").exists(), "MCP mode must not create .agents/calling/.tmp/agent-bridge")
    finally:
        stop_mcp(process)


def test_mcp_submit_writes_run_data_under_logs():
    project_root = ROOT / ".tmp" / f"mcp-project-submit-{uuid.uuid4().hex}"
    run_id = "mcp-submit-test"
    process = start_mcp(project_root)
    try:
        rpc(process, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}, "init")
        result = rpc(process, "tools/call", {"name": "claude_bridge_submit", "arguments": {"planText": "# Plan\nOnly test paths.", "runId": run_id}}, "submit")
        submitted = tool_json(result)
        run_dir = project_root / ".agents" / "calling" / "logs" / "runs" / run_id
        assert_equal(str(run_dir.resolve()), submitted["runDir"], "run data must live under logs/runs")
        assert_true((run_dir / "plan.md").exists(), "submit must write plan.md under logs/runs")
        assert_true((run_dir / "status.json").exists(), "submit must write status.json under logs/runs")
        assert_true(not (project_root / ".agents" / "calling" / ".tmp" / "agent-bridge").exists(), "submit must not create old bridge runtime")
    finally:
        stop_mcp(process)


def test_worker_source_uses_dynamic_project_add_dir():
    worker_source = START_WORKER.read_text(encoding="utf-8")
    assert_true("--add-dir" in worker_source, "Claude command must include --add-dir")
    assert_true("project_root" in worker_source or "projectRoot" in worker_source, "Claude add-dir must be derived from dynamic project root")
    assert_true("D:\\work\\code-ai\\agent-calling" not in worker_source, "Worker source must not hard-code the development project root")


def test_package_json_exposes_agent_calling_bin():
    package_path = ROOT / "package.json"
    assert_true(package_path.exists(), "package.json must exist for npx startup")
    package_json = json.loads(package_path.read_text(encoding="utf-8"))
    assert_equal("agent-calling", package_json["name"], "npm package name should be agent-calling")
    assert_equal("./bin/agent-calling.js", package_json["bin"]["agent-calling"], "package must expose agent-calling bin")


def test_submit_fails_without_worker():
    write_text(PLAN_PATH, "# Test plan\n")
    result = run_cmd(
        "tools/claude_bridge/submit_task.py",
        "--workspace", str(ROOT),
        "--bridge-root", str(BRIDGE_ROOT),
        "--plan-path", str(PLAN_PATH),
        "--run-id", RUN_ID,
    )
    assert_true(result.returncode != 0, "submit must fail when no worker is registered")
    assert_true("未找到可用的 Claude" in (result.stdout + result.stderr), "submit must explain missing Claude worker")


def test_submit_handles_stale_worker_registration_without_traceback():
    stale_root = ROOT / ".tmp" / f"agent-bridge-stale-pid-{uuid.uuid4().hex}"
    plan_path = stale_root / "input-plan.md"
    write_text(plan_path, "# Test plan\n")
    worker_dir = stale_root / "worker"
    worker_dir.mkdir(parents=True, exist_ok=True)
    worker = {
        "pid": 99999999,
        "workspace": str(ROOT),
        "bridgeRoot": str(stale_root),
        "state": "idle",
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "heartbeatAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    write_text(worker_dir / "claude-worker.json", json.dumps(worker, ensure_ascii=False, indent=2))

    result = run_cmd(
        "tools/claude_bridge/submit_task.py",
        "--workspace", str(ROOT),
        "--bridge-root", str(stale_root),
        "--plan-path", str(plan_path),
        "--run-id", "stale-worker-test",
    )
    combined = result.stdout + result.stderr
    assert_true(result.returncode != 0, "submit must fail for stale worker registration")
    assert_true("未找到可用的 Claude" in combined, "submit must explain missing Claude worker for stale registrations")
    assert_true("Traceback" not in combined, "submit must not traceback for stale worker registrations")


def test_worker_stream_json_command_uses_verbose():
    worker_source = START_WORKER.read_text(encoding="utf-8")
    assert_true("stream-json" in worker_source, "worker must use stream-json output")
    assert_true("--verbose" in worker_source, "Claude stream-json output must include --verbose")


def test_submit_wait_and_read_with_registered_worker():
    worker_dir = BRIDGE_ROOT / "worker"
    worker_dir.mkdir(parents=True, exist_ok=True)
    worker = {
        "pid": 0,
        "workspace": str(ROOT),
        "bridgeRoot": str(BRIDGE_ROOT),
        "state": "idle",
        "startedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "heartbeatAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "testMode": True,
    }
    write_text(worker_dir / "claude-worker.json", json.dumps(worker, ensure_ascii=False, indent=2))

    result = run_cmd(
        "tools/claude_bridge/submit_task.py",
        "--workspace", str(ROOT),
        "--bridge-root", str(BRIDGE_ROOT),
        "--plan-path", str(PLAN_PATH),
        "--run-id", RUN_ID,
    )
    assert_equal(0, result.returncode, result.stderr)

    task_path = BRIDGE_ROOT / "tasks" / f"{RUN_ID}.json"
    status_path = BRIDGE_ROOT / "runs" / RUN_ID / "status.json"
    copied_plan = BRIDGE_ROOT / "runs" / RUN_ID / "plan.md"
    assert_true(task_path.exists(), "submit must create task file")
    assert_true(status_path.exists(), "submit must create status file")
    assert_true(copied_plan.exists(), "submit must copy plan")
    status = json.loads(status_path.read_text(encoding="utf-8"))
    assert_equal("queued", status["state"], "initial status must be queued")

    completion_path = BRIDGE_ROOT / "runs" / RUN_ID / "completion.md"
    log_path = BRIDGE_ROOT / "runs" / RUN_ID / "claude.stream.jsonl"
    write_text(completion_path, "done\n")
    write_text(log_path, '{"type":"result"}\n')
    write_text(status_path, json.dumps({
        "runId": RUN_ID,
        "state": "completed",
        "exitCode": 0,
        "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "completionPath": str(completion_path),
        "logPath": str(log_path),
    }, ensure_ascii=False, indent=2))

    wait = run_cmd(
        "tools/claude_bridge/wait_task.py",
        "--workspace", str(ROOT),
        "--bridge-root", str(BRIDGE_ROOT),
        "--run-id", RUN_ID,
        "--timeout-seconds", "5",
    )
    assert_equal(0, wait.returncode, wait.stderr)

    read = run_cmd(
        "tools/claude_bridge/read_run.py",
        "--workspace", str(ROOT),
        "--bridge-root", str(BRIDGE_ROOT),
        "--run-id", RUN_ID,
    )
    assert_equal(0, read.returncode, read.stderr)
    assert_true("completed" in read.stdout, "read must include completed state")
    assert_true(RUN_ID in read.stdout, "read must include run id")


if __name__ == "__main__":
    test_mcp_initialize_reports_agent_calling()
    test_node_bin_mcp_entry_initializes()
    test_mcp_lists_bridge_tools()
    test_mcp_health_uses_agents_calling_logs_without_tmp_runtime()
    test_mcp_submit_writes_run_data_under_logs()
    test_worker_source_uses_dynamic_project_add_dir()
    test_package_json_exposes_agent_calling_bin()
    test_submit_fails_without_worker()
    test_submit_handles_stale_worker_registration_without_traceback()
    test_worker_stream_json_command_uses_verbose()
    test_submit_wait_and_read_with_registered_worker()
    print("claude bridge tests passed")