#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lock watchdog: compare PID locks with live processes.

`--clean` removes locks whose PID is dead. `--kill` lists live python processes
for manual verification (never kills automatically). A clean shutdown should
report CLEAN.
"""
from __future__ import annotations

import argparse
import subprocess

from . import core
from .core import RUN_DIR, emit, pid_alive, read_lock_pid


def list_python_processes() -> list[tuple[int, str]]:
    """Best-effort listing of python processes on Windows and POSIX."""
    try:
        if core.os.name == "nt":
            out = subprocess.check_output(
                ["tasklist", "/FI", "IMAGENAME eq python.exe", "/FO", "CSV", "/NH"],
                text=True,
                errors="replace",
            )
            result = []
            for line in out.splitlines():
                parts = [p.strip('"') for p in line.split('","')]
                if len(parts) >= 2 and parts[0].lower().startswith("python"):
                    result.append((int(parts[1]), parts[0]))
            return result
        out = subprocess.check_output(["ps", "-eo", "pid=,comm="], text=True, errors="replace")
        result = []
        for line in out.splitlines():
            parts = line.split(None, 1)
            if len(parts) == 2 and "python" in parts[1].lower():
                result.append((int(parts[0]), parts[1].strip()))
        return result
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


def run(args) -> int:
    issues = 0
    for path in sorted(RUN_DIR.glob("*.lock")) if RUN_DIR.is_dir() else []:
        pid = read_lock_pid(path)
        status = "NO_PID" if pid is None else ("OK" if pid_alive(pid) else "DEAD_PID")
        emit(f"LOCK {path.name}: pid={pid} {status}")
        if status != "OK":
            issues += 1
            if args.clean and status == "DEAD_PID":
                path.unlink(missing_ok=True)
                emit(f"CLEANED {path.name}")
    if args.kill:
        for pid, name in list_python_processes():
            emit(f"PROCESS pid={pid} name={name}")
    emit(f"WATCHDOG {'CLEAN' if issues == 0 else f'ISSUES={issues}'}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect and optionally clean stale PID locks")
    parser.add_argument("--clean", action="store_true", help="remove locks whose PID is dead")
    parser.add_argument("--kill", action="store_true", help="list python processes for manual review")
    run(parser.parse_args())


if __name__ == "__main__":
    main()
