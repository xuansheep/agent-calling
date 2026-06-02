from __future__ import annotations

import ctypes
import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

TERMINAL_STATES = {"completed", "failed", "blocked"}


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def as_path(value: str | Path) -> Path:
    return Path(value).expanduser().resolve()


def default_bridge_root(workspace: Path) -> Path:
    return workspace / ".tmp" / "agent-bridge"


def ensure_bridge_dirs(bridge_root: Path) -> None:
    for name in ("worker", "tasks", "runs"):
        (bridge_root / name).mkdir(parents=True, exist_ok=True)


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def worker_file(bridge_root: Path) -> Path:
    return bridge_root / "worker" / "claude-worker.json"


def status_file(bridge_root: Path, run_id: str) -> Path:
    return bridge_root / "runs" / run_id / "status.json"


def run_dir(bridge_root: Path, run_id: str) -> Path:
    return bridge_root / "runs" / run_id


def task_file(bridge_root: Path, run_id: str) -> Path:
    return bridge_root / "tasks" / f"{run_id}.json"


def load_worker(bridge_root: Path) -> dict | None:
    path = worker_file(bridge_root)
    if not path.exists():
        return None
    try:
        return read_json(path)
    except Exception:
        return None


def pid_exists(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        process_query_limited_information = 0x1000
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        kernel32.CloseHandle.restype = ctypes.c_bool
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def parse_iso(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except Exception:
        return None


def worker_available(worker: dict | None, max_heartbeat_age_seconds: int) -> bool:
    if not worker:
        return False
    if worker.get("testMode") is True:
        return True
    heartbeat = parse_iso(str(worker.get("heartbeatAt", "")))
    if heartbeat is None:
        return False
    current_time = datetime.now(heartbeat.tzinfo) if heartbeat.tzinfo else datetime.now()
    age = current_time - heartbeat
    if age.total_seconds() > max_heartbeat_age_seconds:
        return False
    try:
        pid = int(worker.get("pid", 0))
    except Exception:
        return False
    return pid_exists(pid)


def require_claude_on_path() -> str:
    claude = shutil.which("claude")
    if not claude:
        raise RuntimeError("未找到 claude 命令，请先确认 Claude Code 已安装并可从 PowerShell 解析。")
    return claude


def print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def exit_with(message: str, code: int) -> int:
    print(message, file=sys.stderr)
    return code