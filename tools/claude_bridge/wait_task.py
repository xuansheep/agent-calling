from __future__ import annotations

import argparse
import time

from common import TERMINAL_STATES, as_path, default_bridge_root, print_json, read_json, status_file


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Wait for a Claude bridge run to finish.")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--bridge-root")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--timeout-seconds", type=int, default=10800)
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    workspace = as_path(args.workspace)
    bridge_root = as_path(args.bridge_root) if args.bridge_root else default_bridge_root(workspace)
    path = status_file(bridge_root, args.run_id)
    deadline = time.time() + args.timeout_seconds

    while time.time() <= deadline:
        if path.exists():
            status = read_json(path)
            state = status.get("state")
            if state in TERMINAL_STATES:
                print_json(status)
                return 0 if state == "completed" else 2
        time.sleep(max(0.2, args.poll_seconds))

    print(f"等待 Claude 执行超时: runId={args.run_id} timeoutSeconds={args.timeout_seconds}")
    return 124


if __name__ == "__main__":
    raise SystemExit(main())