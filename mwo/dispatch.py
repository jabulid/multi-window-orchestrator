#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Worker-pool dispatch, preflight, presence and self-recovery.

The director opens one task at a time by writing an assignment file. Workers
wait on that file, acknowledge it, deliver, and go back to standby. Window
presence is derived from an atomically written business state machine rather
than from process-startup timing.
"""
from __future__ import annotations

import json
import time
from datetime import datetime

from . import core, signals
from .core import (
    ACK_DIR,
    ACK_GRACE_SECONDS,
    ASSIGN_DIR,
    CLOSED_DIR,
    DEFAULT_MAX_TASKS,
    DEFAULT_POLL,
    REASSIGN_DIR,
    RUN_DIR,
    STAFF_FILE,
    MwoError,
    active_preset_config,
    append_event,
    check_id,
    emit,
    get_window_state,
    lock_is_alive,
    now_iso,
    read_json,
    release_lock,
    set_window_state,
    write_json_atomic,
)

STAFF_STATUSES = ("active", "backup", "pending_retire", "retired")
CURSOR_FILE = RUN_DIR / "director-cursor.json"
STATE_STANDBY = "idle"
STATE_ASSIGNED = "assigned"
STATE_WORKING = "working"
STATE_REVIEW = "in_review"
STATE_PENDING = "pending_retire"
ACTIVE_WORK_STATES = (STATE_ASSIGNED, STATE_WORKING, STATE_REVIEW)
WARN_MINUTES = 20


def load_staff() -> dict:
    data = read_json(STAFF_FILE)
    return data if isinstance(data, dict) else {"staff": []}


def save_staff(data: dict) -> None:
    write_json_atomic(STAFF_FILE, data)


def assignment_path(task: str):
    return ASSIGN_DIR / f"{check_id(task, 'task')}.json"


def ack_path(task: str):
    return ACK_DIR / f"{check_id(task, 'task')}.json"


def closed_path(task: str):
    return CLOSED_DIR / f"{check_id(task, 'task')}.json"


def retire_request_path(window: str):
    return RUN_DIR / f"retire-request-{check_id(window, 'window')}.json"


def read_cursor() -> int:
    data = read_json(CURSOR_FILE)
    if isinstance(data, dict) and isinstance(data.get("cursor"), int) and data["cursor"] >= 0:
        return data["cursor"]
    return 0


def write_cursor(value: int) -> None:
    write_json_atomic(CURSOR_FILE, {"cursor": value, "ts": now_iso()})


def validate_roster(staff: dict) -> list[str]:
    issues: list[str] = []
    seen: set[str] = set()
    records = staff.get("staff", []) if isinstance(staff, dict) else []
    if not isinstance(records, list):
        return ["roster: staff is not a list"]
    for rec in records:
        if not isinstance(rec, dict):
            issues.append("roster: non-object record")
            continue
        window = str(rec.get("window") or "")
        if not window:
            issues.append("roster: missing window")
            continue
        try:
            check_id(window, "window")
        except MwoError:
            issues.append(f"invalid-id: {window!r}")
        if rec.get("status") not in STAFF_STATUSES:
            issues.append(f"invalid-status: {window!r} -> {rec.get('status')!r}")
        if window in seen:
            issues.append(f"duplicate-window: {window!r}")
        seen.add(window)
    for lock in sorted(RUN_DIR.glob("assign-*.lock")) if RUN_DIR.is_dir() else []:
        pid = core.read_lock_pid(lock)
        if pid is not None and not core.pid_alive(pid):
            issues.append(f"stale-lock: {lock.name} pid={pid}")
    return issues


def emit_roster_check(staff: dict) -> list[str]:
    issues = validate_roster(staff)
    emit(f"ROSTER_CHECK status={'FAIL' if issues else 'OK'} count={len(staff.get('staff', []))} issues={len(issues)}")
    for issue in issues:
        emit(f"ROSTER_ISSUE {issue}")
    return issues


def find_staff(staff: dict, window: str) -> dict | None:
    for rec in staff.get("staff", []):
        if isinstance(rec, dict) and rec.get("window") == window:
            return rec
    return None


def open_assignment_for(window: str) -> dict | None:
    if not ASSIGN_DIR.is_dir():
        return None
    for path in sorted(ASSIGN_DIR.glob("*.json")):
        data = read_json(path)
        if not isinstance(data, dict):
            continue
        task = str(data.get("task") or path.stem)
        if data.get("window") == window and not closed_path(task).is_file():
            return data
    return None


def cmd_staff(args) -> int:
    staff = load_staff()
    if args.list:
        for rec in staff.get("staff", []):
            if isinstance(rec, dict):
                emit(json.dumps(rec, ensure_ascii=False))
        emit_roster_check(staff)
        return 0
    if args.add:
        windows = [w.strip() for w in args.add.split(",") if w.strip()]
        for w in windows:
            check_id(w, "window")
            if find_staff(staff, w):
                raise MwoError(f"window already in roster: {w}")
            staff["staff"].append({
                "window": w,
                "status": args.status,
                "max_tasks": int(args.max_tasks or DEFAULT_MAX_TASKS),
                "tasks_done": 0,
                "createdAt": now_iso(),
            })
        append_event("staff_add", windows=windows)
        emit(f"STAFF_ADDED count={len(windows)} status={args.status}")
    elif args.promote:
        rec = find_staff(staff, args.promote)
        if not rec:
            raise MwoError(f"unknown window: {args.promote}")
        rec["status"] = "active"
        append_event("staff_promote", window=args.promote)
        emit(f"STAFF_PROMOTED window={args.promote}")
    elif args.retire:
        rec = find_staff(staff, args.retire)
        if not rec:
            raise MwoError(f"unknown window: {args.retire}")
        rec["status"] = "retired"
        rec["retiredAt"] = now_iso()
        append_event("staff_retire", window=args.retire)
        emit(f"STAFF_RETIRED window={args.retire}")
    elif args.set_max_tasks:
        rec = find_staff(staff, args.set_max_tasks)
        if not rec:
            raise MwoError(f"unknown window: {args.set_max_tasks}")
        rec["max_tasks"] = int(args.max_value)
        append_event("staff_max_tasks", window=args.set_max_tasks, max_tasks=rec["max_tasks"])
        emit(f"STAFF_MAX_TASKS window={args.set_max_tasks} max_tasks={rec['max_tasks']}")
    else:
        raise MwoError("specify one of --add, --list, --promote, --retire, --set-max-tasks")
    save_staff(staff)
    return 0


def cmd_assign(args) -> int:
    task = check_id(args.task, "task")
    window = check_id(args.window, "window")
    staff = load_staff()
    rec = find_staff(staff, window)
    if not rec or rec.get("status") != "active":
        raise MwoError(f"window {window} is not active in the roster (promote or add first)")
    if int(rec.get("tasks_done", 0)) >= int(rec.get("max_tasks", DEFAULT_MAX_TASKS)):
        raise MwoError(f"window {window} reached max_tasks; request overtime or promote a backup")
    if assignment_path(task).is_file() and not closed_path(task).is_file():
        raise MwoError(f"task {task} is already open")
    if open_assignment_for(window):
        raise MwoError(f"window {window} already has an open task (one task per worker)")
    if not args.pack:
        raise MwoError("--pack is required (path to the task brief)")
    pack_rel = core.norm_project_path(args.pack, "file")
    data = {
        "task": task,
        "window": window,
        "pack": pack_rel,
        "title": args.title or task,
        "round": 1,
        "assignedAt": now_iso(),
    }
    write_json_atomic(assignment_path(task), data)
    set_window_state(window, STATE_ASSIGNED, task=task, round=1, assignedAt=now_iso())
    emit(f"ASSIGNMENT_CREATED task={task} window={window} pack={pack_rel}")
    append_event("assignment", task=task, window=window, pack=pack_rel)
    return 0


def cmd_wait_assignment(args) -> int:
    window = check_id(args.window, "window")
    lock_name = f"assign-{window}.lock"
    lock_path = core.acquire_lock(lock_name, force=True)
    start = time.monotonic()
    try:
        while True:
            core.guard_lock(lock_name, lock_path)
            staff = load_staff()
            rec = find_staff(staff, window)
            if rec and rec.get("status") == "retired":
                emit("RETIRED window=" + window)
                return 0
            if rec and int(rec.get("tasks_done", 0)) >= int(rec.get("max_tasks", DEFAULT_MAX_TASKS)):
                if not retire_request_path(window).is_file():
                    write_json_atomic(
                        retire_request_path(window),
                        {"window": window, "tasks_done": rec.get("tasks_done", 0),
                         "max_tasks": rec.get("max_tasks"), "ts": now_iso()},
                    )
                    rec["status"] = STATE_PENDING
                    save_staff(staff)
                    emit("RETIRE_REQUEST window=" + window)
                    append_event("retire_request", window=window)
                emit("RETIRE window=" + window)
                return 0
            assignment = open_assignment_for(window)
            if assignment:
                emit(f"ASSIGNMENT task={assignment['task']} pack={assignment.get('pack', '')} "
                     f"file={assignment_path(assignment['task']).name}")
                return 0
            if args.timeout > 0 and time.monotonic() - start >= args.timeout:
                emit("TIMEOUT")
                return 3
            time.sleep(args.poll)
    finally:
        release_lock(lock_name, lock_path)


def cmd_ack(args) -> int:
    task = check_id(args.task, "task")
    window = check_id(args.window, "window")
    assignment = read_json(assignment_path(task))
    if not isinstance(assignment, dict):
        raise MwoError(f"no assignment for task {task}")
    if str(assignment.get("window")) != window:
        raise MwoError(f"task {task} was assigned to {assignment.get('window')}, not {window}")
    if ack_path(task).is_file():
        raise MwoError(f"task {task} is already acknowledged")
    write_json_atomic(ack_path(task), {"task": task, "window": window, "ts": now_iso()})
    set_window_state(window, STATE_WORKING, task=task, started=now_iso())
    write_json_atomic(RUN_DIR / f"working-{window}.json", {"task": task, "started": now_iso()})
    emit(f"ACK task={task} window={window}")
    append_event("ack", task=task, window=window)
    return 0


def cmd_retire_approve(args) -> int:
    window = check_id(args.window, "window")
    staff = load_staff()
    rec = find_staff(staff, window)
    if not rec:
        raise MwoError(f"unknown window: {window}")
    if args.decision == "retire":
        rec["status"] = "retired"
        rec["retiredAt"] = now_iso()
    else:
        rec["status"] = "active"
        rec["max_tasks"] = int(args.max_tasks or rec.get("max_tasks", DEFAULT_MAX_TASKS) + 1)
    save_staff(staff)
    retire_request_path(window).unlink(missing_ok=True)
    emit(f"RETIRE_APPROVED window={window} decision={args.decision} status={rec['status']} max_tasks={rec['max_tasks']}")
    append_event("retire_approved", window=window, decision=args.decision)
    return 0


def cmd_accept_confirm(args) -> int:
    task = check_id(args.task, "task")
    preset = active_preset_config()
    round_no = args.round or 1
    conclusion = read_json(signals.conclusion_path(task, round_no))
    if not isinstance(conclusion, dict) or conclusion.get("verdict") != "pass":
        raise MwoError("cannot confirm without a pass conclusion for this round")
    if preset.get("qa_reviewer"):
        qa = read_json(signals.qa_pass_path(task, round_no))
        if not isinstance(qa, dict) or qa.get("result") != "pass":
            raise MwoError("QA pass signal required before confirm in the active preset")
    if preset.get("assistant"):
        acceptance = read_json(signals.acceptance_path(task, round_no))
        if not isinstance(acceptance, dict) or acceptance.get("result") != "pass":
            raise MwoError("acceptance signal required before confirm in the active preset")
    assignment = read_json(assignment_path(task)) or {}
    signals.close_task(task, count=True, note="director accept-confirm")
    window = str(assignment.get("window", ""))
    if window:
        set_window_state(window, STATE_STANDBY, task="")
    emit(f"ACCEPT_CONFIRMED task={task} closed=True counted=True")
    return 0


def cmd_close(args) -> int:
    task = check_id(args.task, "task")
    assignment = read_json(assignment_path(task)) or {}
    signals.close_task(task, count=False, note=args.note or "manual close")
    window = str(assignment.get("window", ""))
    if window and get_window_state(window).get("task") == task:
        set_window_state(window, STATE_STANDBY, task="")
    emit(f"TASK_CLOSED_MANUAL task={task} counted=False")
    return 0


def cmd_preflight(args) -> int:
    staff = load_staff()
    roster_issues = emit_roster_check(staff)
    run = RUN_DIR
    expected: list[tuple[str, Path]] = []
    preset = active_preset_config()
    for rec in staff.get("staff", []):
        if not isinstance(rec, dict) or rec.get("status") != "active":
            continue
        window = str(rec.get("window", ""))
        if not window.startswith("worker"):
            continue
        state = str(get_window_state(window).get("state", ""))
        if state in ACTIVE_WORK_STATES:
            emit(f"STANDBY_SKIP {window} state={state} (busy, not expected to wait)")
            continue
        expected.append((f"{window} wait-assignment", run / f"assign-{window}.lock"))
    expected.append(("code-reviewer wait-delivery", run / "wait-delivery-any.lock"))
    if preset.get("qa_reviewer"):
        expected.append((f"{preset['qa_reviewer']} wait-qa-review", run / "wait-qa-any.lock"))
    if preset.get("assistant"):
        expected.append((f"{preset['assistant']} wait-acceptance", run / "wait-acceptance-any.lock"))
    missing = [name for name, p in expected if not p.is_file()]
    for name, p in expected:
        emit(f"STANDBY_LOCK {name} {'OK' if p.is_file() else 'MISSING'} file={p.name}")
    if roster_issues or missing:
        for name in missing:
            emit(f"STANDBY_MISSING {name}")
        emit(f"PREFLIGHT_FAIL roster_issues={len(roster_issues)} standby_missing={len(missing)}")
        raise MwoError("preflight failed: fix roster and standby locks before cross-window submit")
    emit("PREFLIGHT_OK roster and standby locks are clean")
    return 0


def _age_seconds(ts: str) -> float:
    try:
        dt = datetime.fromisoformat(ts)
        return max(0.0, (datetime.now().astimezone() - dt).total_seconds())
    except (ValueError, TypeError):
        return 0.0


def cmd_presence(args) -> int:
    warn_sec = int(args.warn_minutes * 60)
    staff = load_staff()
    for rec in staff.get("staff", []):
        if not isinstance(rec, dict):
            continue
        window = str(rec.get("window", ""))
        state = get_window_state(window)
        st = str(state.get("state", ""))
        assign_lock = RUN_DIR / f"assign-{window}.lock"
        working = RUN_DIR / f"working-{window}.json"
        if st == STATE_WORKING or working.is_file() or st == STATE_REVIEW:
            age = _age_seconds(str(state.get("ts") or state.get("started") or ""))
            flag = f" WARN age={int(age // 60)}m" if age > warn_sec else ""
            label = STATE_REVIEW.upper() if st == STATE_REVIEW else STATE_WORKING.upper()
            emit(f"WINDOW {window} {label} task={state.get('task', '')}{flag}")
        elif st == STATE_ASSIGNED:
            age = _age_seconds(str(state.get("ts") or state.get("assignedAt") or ""))
            grace = " GRACE_PERIOD" if age < ACK_GRACE_SECONDS else ""
            emit(f"WINDOW {window} ASSIGNED task={state.get('task', '')} age={int(age // 60)}m{grace}")
        elif assign_lock.is_file() and lock_is_alive(assign_lock):
            emit(f"WINDOW {window} STANDBY")
        elif rec.get("status") == "retired":
            emit(f"WINDOW {window} RETIRED")
        else:
            emit(f"WINDOW {window} NO_STATE (check session)")
    for label, lock in (
        ("code-reviewer", "wait-delivery-any.lock"),
        ("qa-reviewer", "wait-qa-any.lock"),
        ("assistant", "wait-acceptance-any.lock"),
        ("issue-assistant", "wait-issue-any.lock"),
        ("director", "wait-event.lock"),
    ):
        p = RUN_DIR / lock
        emit(f"ROLE {label} {'ONLINE' if lock_is_alive(p) else 'OFFLINE'}")
    return 0


def _window_offline(window: str) -> bool:
    st = str(get_window_state(window).get("state", ""))
    lock = RUN_DIR / f"assign-{window}.lock"
    if st in ACTIVE_WORK_STATES:
        return False
    if st == STATE_ASSIGNED:
        return _age_seconds(str(get_window_state(window).get("ts", ""))) >= ACK_GRACE_SECONDS
    return not (lock.is_file() and lock_is_alive(lock))


def _online_standby_workers(staff: dict) -> list[str]:
    result = []
    for rec in staff.get("staff", []):
        if not isinstance(rec, dict) or rec.get("status") != "active":
            continue
        w = str(rec.get("window", ""))
        if not w.startswith("worker"):
            continue
        if _window_offline(w):
            continue
        if open_assignment_for(w):
            continue
        result.append(w)
    return result


def cmd_auto_recover(args) -> int:
    staff = load_staff()
    reviewer_online = lock_is_alive(RUN_DIR / "wait-delivery-any.lock")
    candidates = _online_standby_workers(staff)
    reassigned = 0
    for path in sorted(ASSIGN_DIR.glob("*.json")) if ASSIGN_DIR.is_dir() else []:
        data = read_json(path)
        if not isinstance(data, dict):
            continue
        task = str(data.get("task") or path.stem)
        if closed_path(task).is_file() or ack_path(task).is_file():
            continue
        origin = str(data.get("window", ""))
        if not _window_offline(origin):
            continue
        if not reviewer_online or not candidates:
            emit(f"HOLD task={task} origin={origin} (no online target or reviewer offline)")
            append_event("auto_recover_hold", task=task, origin=origin)
            continue
        target = candidates[0]
        emit(f"REASSIGNED task={task} from={origin} to={target} dry_run={args.dry_run}")
        if args.dry_run:
            continue
        ts = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S")
        archive = REASSIGN_DIR / ts
        archive.mkdir(parents=True, exist_ok=True)
        backup = dict(data)
        backup["originalWindow"] = origin
        backup["reassignedAt"] = now_iso()
        backup["reassignedTo"] = target
        write_json_atomic(archive / path.name, backup)
        path.unlink(missing_ok=True)
        new_data = dict(data)
        new_data["window"] = target
        new_data["originalWindow"] = origin
        new_data["reassignedAt"] = now_iso()
        write_json_atomic(path, new_data)
        set_window_state(target, STATE_ASSIGNED, task=task, round=data.get("round", 1))
        append_event("auto_reassigned", task=task, origin=origin, window=target)
        reassigned += 1
        candidates.remove(target)
    emit(f"AUTO_RECOVER done reassigned={reassigned} dry_run={args.dry_run}")
    return 0


def cmd_events(args) -> int:
    events = core.read_events()
    for idx in range(max(0, len(events) - args.tail), len(events)):
        emit(f"EVENT#{idx} {json.dumps(events[idx], ensure_ascii=False)}")
    return 0


def cmd_wait_event(args) -> int:
    lock_name = "wait-event.lock"
    lock_path = core.acquire_lock(lock_name, force=True)
    start = time.monotonic()
    try:
        while True:
            core.guard_lock(lock_name, lock_path)
            events = core.read_events()
            cursor = read_cursor()
            if cursor < len(events):
                for idx in range(cursor, len(events)):
                    emit(f"EVENT#{idx} {json.dumps(events[idx], ensure_ascii=False)}")
                write_cursor(len(events))
                return 0
            if args.timeout > 0 and time.monotonic() - start >= args.timeout:
                emit("TIMEOUT patrol")
                if not args.no_auto_recover:
                    class _Dry:
                        dry_run = False
                    cmd_auto_recover(_Dry())
                return 3
            time.sleep(args.poll)
    finally:
        release_lock(lock_name, lock_path)
