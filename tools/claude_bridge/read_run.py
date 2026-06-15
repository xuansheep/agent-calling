from __future__ import annotations

import argparse
from pathlib import Path

from common import as_path, default_bridge_root, read_json, status_file


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Read a Claude bridge run summary.")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--bridge-root")
    parser.add_argument("--run-id", required=True)
    return parser


def maybe_read(path_value: str | None) -> str:
    if not path_value:
        return ""
    path = Path(path_value)
    if not path.exists():
        return ""
    return path.read_text(encoding="utf-8")


def main() -> int:
    args = build_parser().parse_args()
    workspace = as_path(args.workspace)
    bridge_root = as_path(args.bridge_root) if args.bridge_root else default_bridge_root(workspace)
    path = status_file(bridge_root, args.run_id)
    if not path.exists():
        print(f"未找到执行状态: runId={args.run_id}")
        return 2

    status = read_json(path)
    print(f"runId: {status.get('runId')}")
    print(f"status: {status.get('status') or status.get('state')}")
    print(f"state: {status.get('state')}")
    print(f"exitCode: {status.get('exitCode')}")
    print(f"planPath: {status.get('planPath')}")
    print(f"completionPath: {status.get('completionPath')}")
    print(f"logPath: {status.get('logPath')}")
    completion = maybe_read(status.get("completionPath"))
    if completion:
        print("\ncompletion:")
        print(completion.rstrip())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())