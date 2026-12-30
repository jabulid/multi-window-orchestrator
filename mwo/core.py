#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Low-level primitives for multi-window orchestration.

Everything is built on plain files: atomic JSON writes, exclusive PID locks with
self-checking wait loops, an append-only event log, and a small cursor. No
database, no message broker, no third-party dependency.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

if hasattr(sys_stdout := __import__("sys").stdout, "reconfigure"):
    sys_stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys_stderr := __import__("sys").stderr, "reconfigure"):
    sys_stderr.reconfigure(encoding="utf-8", errors="replace")


class MwoError(Exception):
    """Protocol or argument violation -> exit code 2."""


ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,39}$")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def project_root() -> Path:
    override = os.environ.get("MWO_ROOT", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path(__file__).resolve().parent.parent


ROOT = project_root()
STATE_DIR = (
    Path(os.environ["MWO_STATE"]).expanduser().resolve()
    if os.environ.get("MWO_STATE", "").strip()
    else ROOT / ".mwo"
)
SIGNAL_DIR = STATE_DIR / "signals"
RUN_DIR = STATE_DIR / "run"
DISPATCH_DIR = STATE_DIR / "dispatch"
ASSIGN_DIR = DISPATCH_DIR / "assignments"
ACK_DIR = DISPATCH_DIR / "acks"
CLOSED_DIR = DISPATCH_DIR / "closed"
REASSIGN_DIR = DISPATCH_DIR / "reassigned"
STAFF_FILE = DISPATCH_DIR / "staff.json"
EVENT_LOG = DISPATCH_DIR / "events.jsonl"
ISSUE_DIR = DISPATCH_DIR / "issues"
REVIEW_DIR = STATE_DIR / "reviews"
PRESET_FILE = ROOT / "config" / "presets.json"

DEFAULT_POLL = _env_int("MWO_POLL", 2)
ACK_GRACE_SECONDS = _env_int("MWO_ACK_GRACE_SECONDS", 300)
DEFAULT_MAX_TASKS = _env_int("MWO_MAX_TASKS", 5)
MAX_ROUNDS = 3


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def emit(text: str) -> None:
    print(text, flush=True)


def err(text: str) -> None:
    import sys

    print(f"ERROR: {text}", file=sys.stderr, flush=True)


def check_id(value: str, label: str = "id") -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise MwoError(f"invalid {label}: {value!r} (2-40 ASCII letters/digits/_/-, starting alphanumeric)")
    return value


def check_round(value: int) -> int:
    if not isinstance(value, int) or not 1 <= value <= 9:
        raise MwoError("round must be an integer 1..9")
    return value


def read_json(path: Path):
    """Return parsed JSON, or None when the file does not exist."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise MwoError(f"cannot parse JSON at {path}: {exc}") from exc


def write_json_atomic(path: Path, data: dict) -> None:
    """Write via temp file + os.replace so readers never see a partial signal."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def rel(path: Path) -> str:
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def norm_project_path(raw: str, kind: str) -> str:
    """Accept an absolute path or a project-relative path; confine it to ROOT."""
    p = Path(raw)
    if not p.is_absolute():
        p = ROOT / p
    p = p.resolve()
    try:
        relative = p.relative_to(ROOT)
    except ValueError as exc:
        raise MwoError(f"path outside project root: {raw}") from exc
    if kind == "dir" and not p.is_dir():
        raise MwoError(f"directory not found: {relative.as_posix()}")
    if kind == "file" and not p.is_file():
        raise MwoError(f"file not found: {relative.as_posix()}")
    return relative.as_posix()


def acquire_lock(name: str, force: bool = False) -> Path:
    """Create an exclusive PID lock in RUN_DIR; `force` allows one stale retry."""
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    path = RUN_DIR / name
    for attempt in range(2 if force else 1):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, f"pid={os.getpid()}\nstarted={now_iso()}\n".encode("utf-8"))
            finally:
                os.close(fd)
            return path
        except FileExistsError:
            if not force:
                break
            stale = read_lock_pid(path)
            if stale is None:
                path.unlink(missing_ok=True)
                continue
    raise MwoError(f"lock busy: {name} (another wait process is alive; use clean-lock if stale)")


def read_lock_pid(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    match = re.search(r"pid=(\d+)", text)
    return int(match.group(1)) if match else None


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def lock_is_alive(path: Path) -> bool:
    pid = read_lock_pid(path)
    return pid is not None and pid_alive(pid)


def guard_lock(name: str, lock_path: Path) -> None:
    """Self-check on every wait iteration: exit if our lock vanished or was replaced.

    This makes `clean-lock` safe: a leftover pre-clean process notices within one
    poll interval and exits instead of consuming later signals.
    """
    pid = read_lock_pid(lock_path)
    if not lock_path.is_file() or pid != os.getpid():
        emit(f"STALE_LOCK_EXIT lock={name} pid={os.getpid()}")
        raise SystemExit(0)


def release_lock(name: str, lock_path: Path) -> None:
    """Delete a lock only if it still carries our own PID."""
    if read_lock_pid(lock_path) == os.getpid():
        lock_path.unlink(missing_ok=True)


def append_event(event: str, **fields) -> dict:
    record = {"event": event, "ts": now_iso(), **fields}
    EVENT_LOG.parent.mkdir(parents=True, exist_ok=True)
    with EVENT_LOG.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


def read_events() -> list[dict]:
    if not EVENT_LOG.is_file():
        return []
    try:
        lines = [ln for ln in EVENT_LOG.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return []
    events: list[dict] = []
    for idx, line in enumerate(lines):
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            # Ignore an incomplete trailing line until the next poll.
            if idx == len(lines) - 1:
                break
            events.append({"event": "unparsed", "raw": line[:200]})
    return events


def load_presets() -> dict:
    data = read_json(PRESET_FILE)
    if not isinstance(data, dict) or not isinstance(data.get("presets"), dict):
        return {"active_preset": "standard", "presets": {}}
    return data


def active_preset_config() -> dict:
    cfg = load_presets()
    active = cfg.get("active_preset", "")
    presets = cfg.get("presets", {})
    return {"name": active, **(presets.get(active) or {})}


def window_state_file(window: str) -> Path:
    return RUN_DIR / f"window-state-{check_id(window, 'window')}.json"


def get_window_state(window: str) -> dict:
    data = read_json(window_state_file(window))
    return data if isinstance(data, dict) else {}


def set_window_state(window: str, state: str, **fields) -> dict:
    check_id(window, "window")
    record = {"window": window, "state": state, "ts": now_iso(), **fields}
    write_json_atomic(window_state_file(window), record)
    return record
