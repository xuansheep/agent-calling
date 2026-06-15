import base64

import json

import os

import subprocess

import sys

import time

import uuid

from pathlib import Path



ROOT = Path(__file__).resolve().parents[1]

BRIDGE_ROOT = ROOT / ".tmp" / f"agent-calling-test-py-{uuid.uuid4().hex}"

RUN_ID = "test-run-0001"

PLAN_PATH = BRIDGE_ROOT / "input-plan.md"

START_WORKER = ROOT / "tools" / "claude_bridge" / "start_worker.py"

NODE_BIN = ROOT / "bin" / "agent-calling.js"





def today_task_id(task_name):

    return f"{time.strftime('%Y-%m-%d')}-{task_name}"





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





def write_fake_command(command_path, script_path):

    if sys.platform.startswith("win"):

        write_text(command_path, f'@echo off\n"{sys.executable}" "{script_path}" %*\n')

    else:

        write_text(command_path, f'#!/bin/sh\n"{sys.executable}" "{script_path}" "$@"\n')

        command_path.chmod(0o755)





def assert_true(condition, message):

    if not condition:

        raise AssertionError(message)





def assert_equal(expected, actual, message):

    if expected != actual:

        raise AssertionError(f"{message}: expected={expected!r} actual={actual!r}")





def start_mcp(project_root, command=None, env=None):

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

        env=env,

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

        result = rpc(

            process,

            "initialize",

            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},

            "init",

        )

        assert_equal("agent-calling", result["serverInfo"]["name"], "MCP server name must be agent-calling")

        assert_true("logging" not in result["capabilities"], "MCP server must not advertise logging capability")



        message = {"jsonrpc": "2.0", "id": "set-level", "method": "logging/setLevel", "params": {"level": "debug"}}

        process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")

        process.stdin.flush()

        response = json.loads(process.stdout.readline())

        assert_equal("set-level", response.get("id"), "logging/setLevel response id mismatch")

        assert_true("error" in response, "logging/setLevel must be rejected when notifications are removed")

    finally:

        stop_mcp(process)





def test_node_bin_mcp_entry_initializes():

    project_root = ROOT / ".tmp" / f"mcp-project-node-bin-{uuid.uuid4().hex}"

    process = start_mcp(project_root, ["node", str(NODE_BIN), "mcp"])

    try:

        result = rpc(

            process,

            "initialize",

            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},

            "init",

        )

        assert_equal("agent-calling", result["serverInfo"]["name"], "npx-style bin must start agent-calling MCP")

    finally:

        stop_mcp(process)





def test_node_bin_mcp_entry_accepts_window_false():

    project_root = ROOT / ".tmp" / f"mcp-project-node-bin-headless-{uuid.uuid4().hex}"

    process = start_mcp(project_root, ["node", str(NODE_BIN), "mcp", "--window", "false"])

    try:

        rpc(

            process,

            "initialize",

            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},

            "init",

        )

        result = rpc(process, "tools/call", {"name": "claude_bridge_health", "arguments": {}}, "health")

        health = tool_json(result)

        assert_true(health["window"] is False, "node bin must pass --window false to MCP server")

    finally:

        stop_mcp(process)





def test_mcp_lists_bridge_tools():

    project_root = ROOT / ".tmp" / f"mcp-project-tools-{uuid.uuid4().hex}"

    process = start_mcp(project_root)

    try:

        rpc(

            process,

            "initialize",

            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},

            "init",

        )

        result = rpc(process, "tools/list", {}, "tools")

        tools_by_name = {tool["name"]: tool for tool in result["tools"]}

        names = set(tools_by_name)

        assert_equal(

            {"claude_bridge_submit", "claude_bridge_run", "claude_bridge_health"},

            names,

            "MCP must expose only non-streaming bridge tools",

        )

        run_props = tools_by_name["claude_bridge_run"]["inputSchema"]["properties"]

        submit_props = tools_by_name["claude_bridge_submit"]["inputSchema"]["properties"]

        assert_true("taskName" in run_props, "run schema must accept taskName")

        assert_true("taskName" in submit_props, "submit schema must accept taskName")

        assert_true("timeoutSeconds" in run_props, "run schema must allow a terminal status timeout")

        assert_true("pollSeconds" in run_props, "run schema must allow terminal status polling interval")

        for removed_name in [

            "claude_bridge_read",

            "claude_bridge_wait",

            "claude_bridge_cancel",

            "claude_bridge_run_async",

            "claude_bridge_follow",

        ]:

            assert_true(removed_name not in names, f"MCP must not expose removed tool {removed_name}")

    finally:

        stop_mcp(process)



def test_mcp_health_uses_docs_agent_calling_runtime():

    project_root = ROOT / ".tmp" / f"mcp-project-health-{uuid.uuid4().hex}"

    process = start_mcp(project_root)

    try:

        rpc(

            process,

            "initialize",

            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},

            "init",

        )

        result = rpc(process, "tools/call", {"name": "claude_bridge_health", "arguments": {}}, "health")

        health = tool_json(result)

        expected_runtime = project_root / "docs" / "agent-calling"

        assert_equal(str(expected_runtime.resolve()), health["workspace"], "MCP workspace must be docs/agent-calling")

        assert_equal(str(expected_runtime.resolve()), health["logsRoot"], "MCP logs root must be docs/agent-calling")

        assert_true(expected_runtime.exists(), "health must create docs/agent-calling")

        assert_true(

            not (project_root / ".agents" / "calling").exists(),

            "MCP mode must not create .agents/calling",

        )

    finally:

        stop_mcp(process)



def test_mcp_health_reports_launcher_discovery_order():

    project_root = ROOT / ".tmp" / f"mcp-project-launcher-health-{uuid.uuid4().hex}"

    fake_bin = project_root / "fake-bin"

    fake_bin.mkdir(parents=True, exist_ok=True)

    fake_runner = project_root / "fake_launcher.py"

    write_text(fake_runner, "import sys\nfrom pathlib import Path\nPath(sys.argv[1]).write_text('called', encoding='utf-8')\n")

    fake_wt = fake_bin / ("wt.cmd" if sys.platform.startswith("win") else "wt")

    fake_pwsh = fake_bin / ("pwsh.cmd" if sys.platform.startswith("win") else "pwsh")

    fake_powershell = fake_bin / ("powershell.cmd" if sys.platform.startswith("win") else "powershell")

    write_fake_command(fake_wt, fake_runner)

    write_fake_command(fake_pwsh, fake_runner)

    write_fake_command(fake_powershell, fake_runner)



    env_path = str(fake_bin) + (";" if sys.platform.startswith("win") else ":") + os.environ.get("PATH", "")

    process = start_mcp(project_root, env={**os.environ, "PATH": env_path})

    try:

        rpc(process, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}, "init")

        result = rpc(process, "tools/call", {"name": "claude_bridge_health", "arguments": {}}, "launcher-health")

        health = tool_json(result)

        assert_true(health["terminalAvailable"], "health must report Windows Terminal availability")

        assert_true(health["powershell7Available"], "health must report PowerShell 7 availability")

        assert_true(health["windowsPowerShellAvailable"], "health must report Windows PowerShell availability")

        assert_equal("windowsTerminal", health["preferredLauncherType"], "Terminal must be preferred when present")

        assert_equal(str(fake_wt).lower(), str(health["preferredLauncherPath"]).lower(), "preferred launcher must be fake wt")

        assert_equal(str(fake_pwsh).lower(), str(health["powershell7Path"]).lower(), "PowerShell 7 path must come from PATH")

        assert_equal(str(fake_powershell).lower(), str(health["windowsPowerShellPath"]).lower(), "Windows PowerShell path must come from PATH")

    finally:

        stop_mcp(process)





def test_mcp_submit_writes_task_data_under_docs_agent_calling():

    project_root = ROOT / ".tmp" / f"mcp-project-submit-{uuid.uuid4().hex}"

    task_name = "提交 测试-01"

    run_id = today_task_id(task_name)

    process = start_mcp(project_root)

    try:

        rpc(

            process,

            "initialize",

            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},

            "init",

        )

        result = rpc(

            process,

            "tools/call",

            {"name": "claude_bridge_submit", "arguments": {"planText": "# Plan\nOnly test paths.", "taskName": task_name}},

            "submit",

        )

        submitted = tool_json(result)

        run_dir = project_root / "docs" / "agent-calling" / "tasks" / run_id

        assert_equal(run_id, submitted["runId"], "submit must derive runId from yyyy-MM-dd taskName")

        assert_equal("queued", submitted["status"], "submit must expose status field")

        assert_equal(str(run_dir.resolve()), submitted["runDir"], "task data must live under docs/agent-calling/tasks")

        assert_true((run_dir / "plan.md").exists(), "submit must write plan.md under task dir")

        assert_true((run_dir / "status.json").exists(), "submit must write status.json under task dir")

        assert_true((run_dir / "task.json").exists(), "submit must write task.json under task dir")

        assert_true(

            not (project_root / ".agents" / "calling").exists(),

            "submit must not create old .agents/calling runtime",

        )

    finally:

        stop_mcp(process)





def test_mcp_submit_task_name_adds_sequence_for_duplicate_names():

    project_root = ROOT / ".tmp" / f"mcp-project-submit-duplicate-{uuid.uuid4().hex}"

    process = start_mcp(project_root)

    try:

        rpc(

            process,

            "initialize",

            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},

            "init",

        )

        first = rpc(

            process,

            "tools/call",

            {"name": "claude_bridge_submit", "arguments": {"planText": "# Plan\nfirst", "taskName": "重复任务"}},

            "submit-1",

        )

        second = rpc(

            process,

            "tools/call",

            {"name": "claude_bridge_submit", "arguments": {"planText": "# Plan\nsecond", "taskName": "重复任务"}},

            "submit-2",

        )

        assert_equal(today_task_id("重复任务"), tool_json(first)["runId"], "first duplicate task must use base task id")

        assert_equal(today_task_id("重复任务") + "-2", tool_json(second)["runId"], "second duplicate task must add sequence")

    finally:

        stop_mcp(process)





def test_mcp_submit_rejects_unsafe_task_name():

    project_root = ROOT / ".tmp" / f"mcp-project-submit-invalid-{uuid.uuid4().hex}"

    process = start_mcp(project_root)

    try:

        rpc(

            process,

            "initialize",

            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},

            "init",

        )

        message = {

            "jsonrpc": "2.0",

            "id": "submit-invalid-task-name",

            "method": "tools/call",

            "params": {"name": "claude_bridge_submit", "arguments": {"planText": "# Plan", "taskName": "bad/name"}},

        }

        process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")

        process.stdin.flush()

        response = json.loads(process.stdout.readline())

        assert_equal("submit-invalid-task-name", response.get("id"), "invalid taskName response id mismatch")

        assert_true("error" in response, "unsafe taskName must be rejected")

        assert_true("taskName" in response["error"].get("message", ""), "unsafe taskName error must mention taskName")

    finally:

        stop_mcp(process)





def test_worker_source_uses_dynamic_project_add_dir():

    worker_source = START_WORKER.read_text(encoding="utf-8")

    assert_true("--add-dir" in worker_source, "Claude command must include --add-dir")

    assert_true(

        "project_root" in worker_source or "projectRoot" in worker_source,

        "Claude add-dir must be derived from dynamic project root",

    )

    assert_true(

        "D:\\work\\code-ai\\agent-calling" not in worker_source,

        "Worker source must not hard-code the development project root",

    )





def test_package_json_exposes_agent_calling_bin():

    package_path = ROOT / "package.json"

    assert_true(package_path.exists(), "package.json must exist for npx startup")

    package_json = json.loads(package_path.read_text(encoding="utf-8"))

    assert_equal("agent-calling", package_json["name"], "npm package name should be agent-calling")

    assert_equal(

        "./bin/agent-calling.js", package_json["bin"]["agent-calling"], "package must expose agent-calling bin"

    )





def test_submit_fails_without_worker():

    write_text(PLAN_PATH, "# Test plan\n")

    result = run_cmd(

        "tools/claude_bridge/submit_task.py",

        "--workspace",

        str(ROOT),

        "--bridge-root",

        str(BRIDGE_ROOT),

        "--plan-path",

        str(PLAN_PATH),

        "--run-id",

        RUN_ID,

    )

    assert_true(result.returncode != 0, "submit must fail when no worker is registered")

    assert_true("未找到可用的 Claude" in (result.stdout + result.stderr), "submit must explain missing Claude worker")





def test_submit_handles_stale_worker_registration_without_traceback():

    stale_root = ROOT / ".tmp" / f"agent-calling-stale-pid-{uuid.uuid4().hex}"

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

        "--workspace",

        str(ROOT),

        "--bridge-root",

        str(stale_root),

        "--plan-path",

        str(plan_path),

        "--run-id",

        "stale-worker-test",

    )

    combined = result.stdout + result.stderr

    assert_true(result.returncode != 0, "submit must fail for stale worker registration")

    assert_true("未找到可用的 Claude" in combined, "submit must explain missing Claude worker for stale registrations")

    assert_true("Traceback" not in combined, "submit must not traceback for stale worker registrations")





def test_mcp_rejects_old_streaming_tool_names():

    project_root = ROOT / ".tmp" / f"mcp-project-old-tools-{uuid.uuid4().hex}"

    process = start_mcp(project_root)

    try:

        rpc(

            process,

            "initialize",

            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},

            "init",

        )

        for tool_name in ["claude_bridge_read", "claude_bridge_run_async", "claude_bridge_follow"]:

            message = {

                "jsonrpc": "2.0",

                "id": tool_name,

                "method": "tools/call",

                "params": {"name": tool_name, "arguments": {"runId": "missing"}},

            }

            process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")

            process.stdin.flush()

            response = json.loads(process.stdout.readline())

            assert_equal(tool_name, response.get("id"), f"MCP response id mismatch for {tool_name}")

            assert_true("error" in response, f"old tool {tool_name} must be rejected")

            assert_true(

                "unknown tool" in response["error"].get("message", ""), f"old tool {tool_name} must report unknown tool"

            )

    finally:

        stop_mcp(process)





def test_worker_command_uses_bypass_permissions():

    worker_source = START_WORKER.read_text(encoding="utf-8")

    assert_true("bypassPermissions" in worker_source, "Claude command must use bypassPermissions")

    assert_true(

        '"default",\n        "--add-dir"' not in worker_source, "Claude command must not use default permission mode"

    )



def test_mcp_run_defaults_to_background_without_terminal_launcher():

    project_root = ROOT / ".tmp" / f"mcp-project-background-run-{uuid.uuid4().hex}"

    fake_bin = project_root / "fake-bin"

    fake_bin.mkdir(parents=True, exist_ok=True)

    fake_claude = fake_bin / ("claude.cmd" if sys.platform.startswith("win") else "claude")

    fake_claude_py = project_root / "fake_claude_background.py"

    write_fake_command(fake_claude, fake_claude_py)

    write_text(fake_claude_py, """

import json

import sys

sys.stdin.read()

print(json.dumps({'type': 'content', 'text': 'background progress line'}), flush=True)

print(json.dumps({'type': 'result', 'result': 'background launcher result'}), flush=True)

""".lstrip())



    env_path = str(fake_bin) + (";" if sys.platform.startswith("win") else ":") + os.environ.get("PATH", "")

    process = start_mcp(project_root, env={**os.environ, "PATH": env_path})

    try:

        rpc(process, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}, "init")

        health_result = rpc(process, "tools/call", {"name": "claude_bridge_health", "arguments": {}}, "background-health")

        health = tool_json(health_result)

        assert_true(health["window"] is False, "health must report disabled window mode by default")



        result = rpc(process, "tools/call", {"name": "claude_bridge_run", "arguments": {"planText": "# Plan\nbackground", "taskName": "background-run", "timeoutSeconds": 10, "pollSeconds": 0.1}}, "background-run-call")

        run_result = tool_json(result)

        assert_equal("completed", run_result["status"]["status"], "background run must complete without a terminal launcher")

        assert_true("background launcher result" in run_result["completion"], "background run must return Claude completion text")

        assert_true(run_result["worker"]["opened"] is False, "background mode must not report an opened window")

        assert_equal("background", run_result["worker"]["launcherType"], "background mode must report background launcher type")

        assert_equal("backgroundWorker", run_result["worker"]["launchMode"], "background mode must report background worker launch mode")



        run_dir = project_root / "docs" / "agent-calling" / "tasks" / today_task_id("background-run")

        assert_true((run_dir / "worker.stdout.log").exists(), "background worker stdout log must be written under run dir")

        assert_true((run_dir / "worker.stderr.log").exists(), "background worker stderr log must be written under run dir")

        assert_true(not (project_root / "wt-args.json").exists(), "background run must not invoke wt")

        assert_true(not (project_root / "pwsh-args.json").exists(), "background run must not invoke pwsh")

    finally:

        stop_mcp(process)





def test_mcp_run_prefers_windows_terminal_when_available():

    project_root = ROOT / ".tmp" / f"mcp-project-terminal-run-{uuid.uuid4().hex}"

    fake_bin = project_root / "fake-bin"

    fake_bin.mkdir(parents=True, exist_ok=True)

    fake_wt = fake_bin / ("wt.cmd" if sys.platform.startswith("win") else "wt")

    fake_wt_py = project_root / "fake_wt.py"

    fake_pwsh = fake_bin / ("pwsh.cmd" if sys.platform.startswith("win") else "pwsh")

    fake_pwsh_py = project_root / "fake_pwsh_terminal.py"

    fake_claude = fake_bin / ("claude.cmd" if sys.platform.startswith("win") else "claude")

    fake_claude_py = project_root / "fake_claude_terminal.py"

    write_fake_command(fake_wt, fake_wt_py)

    write_fake_command(fake_pwsh, fake_pwsh_py)

    write_fake_command(fake_claude, fake_claude_py)

    write_text(fake_wt_py, """

import base64

import json

import os

import shlex

import subprocess

import sys

from pathlib import Path

args = sys.argv[1:]

Path('wt-args.json').write_text(json.dumps(args), encoding='utf-8')

encoded = args[args.index('-EncodedCommand') + 1]

script = base64.b64decode(encoded).decode('utf-16le')

Path('wt-script.txt').write_text(script, encoding='utf-8')

command_line = next(line[2:] for line in script.splitlines() if line.startswith('& '))

stdout = Path('terminal-worker.stdout').open('ab')

stderr = Path('terminal-worker.stderr').open('ab')

subprocess.Popen(shlex.split(command_line, posix=True), cwd=Path.cwd(), env=os.environ.copy(), stdout=stdout, stderr=stderr)

""".lstrip())

    write_text(fake_pwsh_py, """

import json

import sys

from pathlib import Path

Path('unexpected-pwsh-args.json').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')

""".lstrip())

    write_text(fake_claude_py, """

import json

import sys

sys.stdin.read()

print(json.dumps({'type': 'result', 'result': 'terminal launcher result'}), flush=True)

""".lstrip())



    env_path = str(fake_bin) + (";" if sys.platform.startswith("win") else ":") + os.environ.get("PATH", "")

    process = start_mcp(project_root, env={**os.environ, "PATH": env_path}, command=[sys.executable, str(START_WORKER), "--mcp", "--window", "true"])

    try:

        rpc(process, "initialize", {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}, "init")

        result = rpc(process, "tools/call", {"name": "claude_bridge_run", "arguments": {"planText": "# Plan\nterminal", "taskName": "terminal-run", "timeoutSeconds": 10, "pollSeconds": 0.1}}, "terminal-run-call")

        run_result = tool_json(result)

        assert_equal("completed", run_result["status"]["status"], "run must complete through terminal launcher")

        assert_true("terminal launcher result" in run_result["completion"], "run must return completion from terminal launcher")

        assert_equal("encodedCommand", run_result["worker"]["launchMode"], "launcher still uses EncodedCommand transport")

        assert_equal("windowsTerminal", run_result["worker"]["launcherType"], "run must prefer Windows Terminal")

        assert_equal(str(fake_wt).lower(), str(run_result["worker"]["launcherPath"]).lower(), "worker must report terminal path")

        assert_equal(str(fake_pwsh).lower(), str(run_result["worker"]["powershellPath"]).lower(), "worker must report shell used inside terminal")

        assert_true((project_root / "wt-args.json").exists(), "run must invoke wt when it is available")

        assert_true(not (project_root / "unexpected-pwsh-args.json").exists(), "run must not invoke pwsh directly when wt exists")

        args = json.loads((project_root / "wt-args.json").read_text(encoding="utf-8"))

        assert_true("-NoExit" not in args, "Terminal worker window must not force NoExit")

        assert_true("-EncodedCommand" in args, "Terminal launcher must pass EncodedCommand to the inner shell")

        assert_true("-File" not in args, "Terminal launcher must not use a generated ps1 file")

    finally:

        stop_mcp(process)





def test_mcp_run_launches_visible_powershell_worker_without_notifications():

    project_root = ROOT / ".tmp" / f"mcp-project-window-run-{uuid.uuid4().hex}"

    fake_bin = project_root / "fake-bin"

    fake_bin.mkdir(parents=True, exist_ok=True)

    fake_pwsh = fake_bin / ("pwsh.cmd" if sys.platform.startswith("win") else "pwsh")

    fake_pwsh_py = project_root / "fake_pwsh.py"

    fake_claude = fake_bin / ("claude.cmd" if sys.platform.startswith("win") else "claude")

    fake_claude_py = project_root / "fake_claude.py"

    if sys.platform.startswith("win"):

        write_text(fake_pwsh, f'@echo off\n"{sys.executable}" "{fake_pwsh_py}" %*\n')

        write_text(fake_claude, f'@echo off\n"{sys.executable}" "{fake_claude_py}" %*\n')

    else:

        write_text(fake_pwsh, f'#!/bin/sh\n"{sys.executable}" "{fake_pwsh_py}" "$@"\n')

        write_text(fake_claude, f'#!/bin/sh\n"{sys.executable}" "{fake_claude_py}" "$@"\n')

        fake_pwsh.chmod(0o755)

        fake_claude.chmod(0o755)

    write_text(

        fake_pwsh_py,

        """

import base64

import json

import os

import shlex

import subprocess

import sys

from pathlib import Path

args = sys.argv[1:]

Path('pwsh-args.json').write_text(json.dumps(args), encoding='utf-8')

encoded = args[args.index('-EncodedCommand') + 1]

script = base64.b64decode(encoded).decode('utf-16le')

Path('pwsh-script.txt').write_text(script, encoding='utf-8')

command_line = next(line[2:] for line in script.splitlines() if line.startswith('& '))

stdout = Path('worker-window.stdout').open('ab')

stderr = Path('worker-window.stderr').open('ab')

subprocess.Popen(shlex.split(command_line, posix=True), cwd=Path.cwd(), env=os.environ.copy(), stdout=stdout, stderr=stderr)

""".lstrip(),

    )

    write_text(

        fake_claude_py,

        """

import json

import sys

sys.stdin.read()

print(json.dumps({'type': 'content', 'text': 'window progress line'}), flush=True)

print(json.dumps({'type': 'result', 'result': 'final MCP run result'}), flush=True)

""".lstrip(),

    )



    env_path = str(fake_bin) + (";" if sys.platform.startswith("win") else ":") + os.environ.get("PATH", "")

    env = {**os.environ, "PATH": env_path, "AGENT_CALLING_DISABLE_NEW_CONSOLE": "1"}

    process = start_mcp(project_root, env=env, command=[sys.executable, str(START_WORKER), "--mcp", "--window", "true"])

    try:

        rpc(

            process,

            "initialize",

            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},

            "init",

        )

        result = rpc(

            process,

            "tools/call",

            {

                "name": "claude_bridge_run",

                "arguments": {

                    "planText": "# Plan\nwindow",

                    "taskName": "window-run",

                    "timeoutSeconds": 10,

                    "pollSeconds": 0.1,

                },

            },

            "window-run-call",

        )

        run_result = tool_json(result)

        assert_equal("completed", run_result["status"]["status"], "run must wait for the worker terminal status")

        assert_true("final MCP run result" in run_result["completion"], "run must return Claude completion text")

        assert_true(run_result["worker"]["opened"], "run must launch a visible PowerShell worker when none exists")

        run_dir = project_root / "docs" / "agent-calling" / "tasks" / today_task_id("window-run")

        task_path = run_dir / "task.json"

        assert_true(task_path.exists(), "run must queue a task for the independent worker")

        assert_true((run_dir / "status.json").exists(), "run must write status for later read")



        args_path = project_root / "pwsh-args.json"

        assert_true(args_path.exists(), "run must invoke pwsh to open the worker window")

        args = json.loads(args_path.read_text(encoding="utf-8"))

        assert_true("-NoExit" not in args, "PowerShell worker window must close after the one-shot run")

        assert_true("-EncodedCommand" in args, "PowerShell worker must launch through EncodedCommand")

        assert_true("-File" not in args, "PowerShell worker must not launch through a generated ps1 file")

        encoded = args[args.index("-EncodedCommand") + 1]

        script = base64.b64decode(encoded).decode("utf-16le")

        assert_true("--bridge-root" in script, "encoded launch command must pass the MCP logs bridge root")

        assert_true("--workspace" in script, "encoded launch command must pass the project workspace")

        assert_true("--once" in script, "encoded launch command must run a one-shot worker")

        assert_true("--run-id" in script and today_task_id("window-run") in script, "encoded launch command must target this run id")

        assert_true("start_worker.py" in script, "encoded launch command must run the worker script directly")

        assert_true("kept open" not in script, "encoded launch command must not keep the PowerShell window open")

        script_path = project_root / "docs" / "agent-calling" / "worker" / "start-claude-worker.ps1"

        assert_true(not script_path.exists(), "run must not generate a ps1 worker launch script")

        assert_equal("encodedCommand", run_result["worker"]["launchMode"], "worker result must report encoded launch mode")

        assert_true("launchScriptPath" not in run_result["worker"], "worker result must not expose a ps1 path")

        assert_true("cursor" not in run_result, "run must not expose streaming cursors")

    finally:

        stop_mcp(process)



def test_mcp_run_timeout_returns_tool_error_without_streaming():

    project_root = ROOT / ".tmp" / f"mcp-project-window-timeout-{uuid.uuid4().hex}"

    fake_bin = project_root / "fake-bin"

    fake_bin.mkdir(parents=True, exist_ok=True)

    fake_pwsh = fake_bin / ("pwsh.cmd" if sys.platform.startswith("win") else "pwsh")

    fake_pwsh_py = project_root / "fake_pwsh_timeout.py"

    if sys.platform.startswith("win"):

        write_text(fake_pwsh, f'@echo off\n"{sys.executable}" "{fake_pwsh_py}" %*\n')

    else:

        write_text(fake_pwsh, f'#!/bin/sh\n"{sys.executable}" "{fake_pwsh_py}" "$@"\n')

        fake_pwsh.chmod(0o755)

    write_text(

        fake_pwsh_py,

        """

import json

import sys

from pathlib import Path

Path('pwsh-timeout-args.json').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')

""".lstrip(),

    )



    env_path = str(fake_bin) + (";" if sys.platform.startswith("win") else ":") + os.environ.get("PATH", "")

    env = {**os.environ, "PATH": env_path, "AGENT_CALLING_DISABLE_NEW_CONSOLE": "1"}

    process = start_mcp(project_root, env=env, command=[sys.executable, str(START_WORKER), "--mcp", "--window", "true"])

    try:

        rpc(

            process,

            "initialize",

            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}},

            "init",

        )

        result = rpc(

            process,

            "tools/call",

            {

                "name": "claude_bridge_run",

                "arguments": {

                    "planText": "# Plan\ntimeout",

                    "taskName": "timeout-run",

                    "timeoutSeconds": 0.2,

                    "pollSeconds": 0.05,

                },

            },

            "timeout-run-call",

        )

        assert_true(result.get("isError") is True, "run timeout must be returned as a tool error")

        text = tool_text(result)

        assert_true(today_task_id("timeout-run") in text, "timeout error must include run id")

        assert_true("timeoutSeconds=0.2" in text, "timeout error must include timeoutSeconds")

        assert_true("cursor" not in text, "timeout error must not mention streaming cursors")

    finally:

        stop_mcp(process)



def test_legacy_worker_displays_claude_output_and_writes_completion():

    project_root = ROOT / ".tmp" / f"worker-window-display-{uuid.uuid4().hex}"

    bridge_root = project_root / "docs" / "agent-calling"

    run_id = "worker-display-run"

    run_dir = bridge_root / "tasks" / run_id

    fake_bin = project_root / "fake-bin"

    fake_bin.mkdir(parents=True, exist_ok=True)

    fake_claude = fake_bin / ("claude.cmd" if sys.platform.startswith("win") else "claude")

    fake_claude_py = project_root / "fake_claude.py"

    if sys.platform.startswith("win"):

        write_text(fake_claude, f'@echo off\n"{sys.executable}" "{fake_claude_py}" %*\n')

    else:

        write_text(fake_claude, f'#!/bin/sh\n"{sys.executable}" "{fake_claude_py}" "$@"\n')

        fake_claude.chmod(0o755)

    write_text(

        fake_claude_py,

        """

import json

import sys

from pathlib import Path

Path('claude-args.json').write_text(json.dumps(sys.argv[1:]), encoding='utf-8')

sys.stdin.read()

print(json.dumps({'type': 'content', 'text': 'first window line'}), flush=True)

print(json.dumps({'type': 'result', 'result': 'final window result'}), flush=True)

""".lstrip(),

    )

    other_run_id = "older-queued-run"

    other_run_dir = bridge_root / "tasks" / other_run_id

    write_text(other_run_dir / "plan.md", "# Plan\nolder queued\n")

    write_text(

        other_run_dir / "status.json",

        json.dumps(

            {

                "runId": other_run_id,

                "status": "queued",

                "state": "queued",

                "exitCode": None,

                "planPath": str(other_run_dir / "plan.md"),

                "completionPath": str(other_run_dir / "completion.md"),

                "logPath": str(other_run_dir / "claude.stream.jsonl"),

            },

            ensure_ascii=False,

            indent=2,

        ),

    )

    write_text(

        other_run_dir / "task.json",

        json.dumps(

            {

                "runId": other_run_id,

                "workspace": str(project_root),

                "bridgeRoot": str(bridge_root),

                "runDir": str(other_run_dir),

                "planPath": str(other_run_dir / "plan.md"),

            },

            ensure_ascii=False,

            indent=2,

        ),

    )



    write_text(run_dir / "plan.md", "# Plan\nwindow display\n")

    write_text(

        run_dir / "status.json",

        json.dumps(

            {

                "runId": run_id,

                "status": "queued",

                "state": "queued",

                "exitCode": None,

                "planPath": str(run_dir / "plan.md"),

                "completionPath": str(run_dir / "completion.md"),

                "logPath": str(run_dir / "claude.stream.jsonl"),

            },

            ensure_ascii=False,

            indent=2,

        ),

    )

    write_text(

        run_dir / "task.json",

        json.dumps(

            {

                "runId": run_id,

                "workspace": str(project_root),

                "bridgeRoot": str(bridge_root),

                "runDir": str(run_dir),

                "planPath": str(run_dir / "plan.md"),

            },

            ensure_ascii=False,

            indent=2,

        ),

    )



    env_path = str(fake_bin) + (";" if sys.platform.startswith("win") else ":") + os.environ.get("PATH", "")

    result = subprocess.run(

        [

            sys.executable,

            str(START_WORKER),

            "--workspace",

            str(project_root),

            "--bridge-root",

            str(bridge_root),

            "--once",

            "--run-id",

            run_id,

        ],

        cwd=ROOT,

        text=True,

        encoding="utf-8",

        stdout=subprocess.PIPE,

        stderr=subprocess.PIPE,

        env={**os.environ, "PATH": env_path},

        timeout=10,

    )

    assert_equal(0, result.returncode, result.stderr)

    assert_true("first window line" in result.stdout, "worker window must show Claude text output")

    assert_true('{"type":' not in result.stdout, "worker window must not show raw stream-json lines")

    status = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))

    assert_equal("completed", status["status"], "worker must mark completed runs")

    other_status = json.loads((other_run_dir / "status.json").read_text(encoding="utf-8"))

    assert_equal("queued", other_status["status"], "targeted one-shot worker must leave other queued runs untouched")

    completion = (run_dir / "completion.md").read_text(encoding="utf-8")

    assert_true("final window result" in completion, "completion must include Claude final result")

    args = json.loads((project_root / "claude-args.json").read_text(encoding="utf-8"))

    assert_true("--add-dir" in args and str(project_root) in args, "worker must add the project root to Claude")





def test_worker_stream_json_command_uses_verbose():

    worker_source = START_WORKER.read_text(encoding="utf-8")

    assert_true("stream-json" in worker_source, "worker must use stream-json output")

    assert_true("--verbose" in worker_source, "Claude stream-json output must include --verbose")





def test_submit_and_read_with_registered_worker():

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

        "--workspace",

        str(ROOT),

        "--bridge-root",

        str(BRIDGE_ROOT),

        "--plan-path",

        str(PLAN_PATH),

        "--run-id",

        RUN_ID,

    )

    assert_equal(0, result.returncode, result.stderr)



    task_path = BRIDGE_ROOT / "tasks" / RUN_ID / "task.json"

    status_path = BRIDGE_ROOT / "tasks" / RUN_ID / "status.json"

    copied_plan = BRIDGE_ROOT / "tasks" / RUN_ID / "plan.md"

    assert_true(task_path.exists(), "submit must create task file")

    assert_true(status_path.exists(), "submit must create status file")

    assert_true(copied_plan.exists(), "submit must copy plan")

    status = json.loads(status_path.read_text(encoding="utf-8"))

    assert_equal("queued", status["status"], "initial status must be queued")



    completion_path = BRIDGE_ROOT / "tasks" / RUN_ID / "completion.md"

    log_path = BRIDGE_ROOT / "tasks" / RUN_ID / "claude.stream.jsonl"

    write_text(completion_path, "done\n")

    write_text(log_path, '{"type":"result"}\n')

    write_text(

        status_path,

        json.dumps(

            {

                "runId": RUN_ID,

                "status": "completed",

                "state": "completed",

                "exitCode": 0,

                "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),

                "completionPath": str(completion_path),

                "logPath": str(log_path),

            },

            ensure_ascii=False,

            indent=2,

        ),

    )



    read = run_cmd(

        "tools/claude_bridge/read_run.py",

        "--workspace",

        str(ROOT),

        "--bridge-root",

        str(BRIDGE_ROOT),

        "--run-id",

        RUN_ID,

    )

    assert_equal(0, read.returncode, read.stderr)

    assert_true("completed" in read.stdout, "read must include completed state")

    assert_true(RUN_ID in read.stdout, "read must include run id")





if __name__ == "__main__":

    test_mcp_initialize_reports_agent_calling()

    test_node_bin_mcp_entry_initializes()

    test_node_bin_mcp_entry_accepts_window_false()

    test_mcp_lists_bridge_tools()

    test_mcp_rejects_old_streaming_tool_names()

    test_mcp_health_uses_docs_agent_calling_runtime()

    test_mcp_health_reports_launcher_discovery_order()

    test_mcp_submit_writes_task_data_under_docs_agent_calling()

    test_mcp_submit_task_name_adds_sequence_for_duplicate_names()

    test_mcp_submit_rejects_unsafe_task_name()

    test_worker_source_uses_dynamic_project_add_dir()

    test_package_json_exposes_agent_calling_bin()

    test_submit_fails_without_worker()

    test_submit_handles_stale_worker_registration_without_traceback()

    test_worker_command_uses_bypass_permissions()

    test_worker_stream_json_command_uses_verbose()

    test_mcp_run_defaults_to_background_without_terminal_launcher()

    test_mcp_run_prefers_windows_terminal_when_available()

    test_mcp_run_launches_visible_powershell_worker_without_notifications()

    test_mcp_run_timeout_returns_tool_error_without_streaming()

    test_legacy_worker_displays_claude_output_and_writes_completion()

    test_submit_and_read_with_registered_worker()

    print("claude bridge tests passed")

