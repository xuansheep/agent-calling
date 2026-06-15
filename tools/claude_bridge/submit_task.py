from __future__ import annotations

import argparse
import shutil
import uuid
from pathlib import Path

from common import (
    as_path,
    default_bridge_root,
    ensure_bridge_dirs,
    load_worker,
    now_iso,
    print_json,
    run_dir,
    status_file,
    task_file,
    worker_available,
    write_json,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Submit a Codex plan to a visible Claude worker window.")
    parser.add_argument("--workspace", default=".", help="Workspace root. Defaults to current directory.")
    parser.add_argument("--bridge-root", help="Bridge runtime directory. Defaults to <workspace>/.tmp/agent-calling.")
    parser.add_argument("--plan-path", required=True, help="Markdown plan file to hand to Claude.")
    parser.add_argument("--run-id", help="Optional run id. Generated when omitted.")
    parser.add_argument("--heartbeat-timeout-seconds", type=int, default=30)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    workspace = as_path(args.workspace)
    bridge_root = as_path(args.bridge_root) if args.bridge_root else default_bridge_root(workspace)
    plan_path = as_path(args.plan_path)
    run_id = args.run_id or f"run-{uuid.uuid4()}"

    if not plan_path.exists():
        print(f"计划文件不存在: {plan_path}")
        return 2

    ensure_bridge_dirs(bridge_root)
    worker = load_worker(bridge_root)
    if not worker_available(worker, args.heartbeat_timeout_seconds):
        print("未找到可用的 Claude 执行窗口，请先在独立 PowerShell 中运行 start_worker.py。")
        return 3

    current_run_dir = run_dir(bridge_root, run_id)
    current_task_file = task_file(bridge_root, run_id)
    if current_task_file.exists() or current_run_dir.exists():
        print(f"runId 已存在，避免覆盖已有执行记录: {run_id}")
        return 4

    current_run_dir.mkdir(parents=True, exist_ok=True)
    copied_plan = current_run_dir / "plan.md"
    shutil.copyfile(plan_path, copied_plan)

    status = {
        "runId": run_id,
        "status": "queued",
        "state": "queued",
        "exitCode": None,
        "createdAt": now_iso(),
        "updatedAt": now_iso(),
        "planPath": str(copied_plan),
        "completionPath": str(current_run_dir / "completion.md"),
        "logPath": str(current_run_dir / "claude.stream.jsonl"),
    }
    task = {
        "runId": run_id,
        "workspace": str(workspace),
        "bridgeRoot": str(bridge_root),
        "runDir": str(current_run_dir),
        "planPath": str(copied_plan),
        "createdAt": now_iso(),
    }
    write_json(status_file(bridge_root, run_id), status)
    write_json(current_task_file, task)
    print_json({"runId": run_id, "status": "queued", "state": "queued", "statusPath": str(status_file(bridge_root, run_id))})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())