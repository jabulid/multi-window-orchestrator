#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""File-signal protocol and background wait loops.

One signal file per (task, round, stage). Signals are write-once, written
atomically by this module, and never edited by hand. A background wait process
exits 0 when its condition is met; the host then wakes the corresponding chat
session with a task-completion notification.
"""
from __future__ import annotations

import re
import time
from pathlib import Path

from . import core
from .core import (
    ACK_DIR,
    ASSIGN_DIR,
    ACK_GRACE_SECONDS,
    CLOSED_DIR,
    DEFAULT_POLL,
    ISSUE_DIR,
    MAX_ROUNDS,
    REVIEW_DIR,
    RUN_DIR,
    SIGNAL_DIR,
    MwoError,
    active_preset_config,
    append_event,
    check_id,
    check_round,
    emit,
    get_window_state,
    guard_lock,
    load_presets,
    norm_project_path,
    now_iso,
    read_json,
    release_lock,
    set_window_state,
    write_json_atomic,
)

ISSUE_KINDS = ("problem", "requirement", "other")
RETARD = "retire-reviewer.flag"


def task_dir(task: str) -> Path:
    return SIGNAL_DIR / check_id(task, "task")


def signal_path(task: str, kind: str, round_no: int) -> Path:
    return task_dir(task) / f"{kind}-r{round_no}.json"


def delivery_path(task: str, round_no: int) -> Path:
    return signal_path(task, "delivery", round_no)


def conclusion_path(task: str, round_no: int) -> Path:
    return signal_path(task, "conclusion", round_no)


def acceptance_path(task: str, round_no: int) -> Path:
    return signal_path(task, "acceptance", round_no)


def qa_pass_path(task: str, round_no: int) -> Path:
    return signal_path(task, "qa-pass", round_no)


def qa_reject_path(task: str, round_no: int) -> Path:
    return signal_path(task, "qa-reject", round_no)


def review_return_path(task: str, round_no: int) -> Path:
    return signal_path(task, "review-return", round_no)


def rework_request_path(task: str, round_no: int) -> Path:
    return signal_path(task, "rework-request", round_no)


def rework_assign_path(task: str, round_no: int) -> Path:
    return signal_path(task, "rework-assign", round_no)


def default_report_dir(task: str, round_no: int) -> Path:
    return REVIEW_DIR / check_id(task, "task") / f"r{check_round(round_no)}"


def check_review_artifacts(raw_dir: str, raw_issues: str | None) -> tuple[str, str]:
    rel = norm_project_path(raw_dir, "dir")
    directory = core.ROOT / rel
    for name in ("review-report.md", "issue-list.md"):
        if not (directory / name).is_file():
            raise MwoError(f"incomplete review artifacts: {rel} is missing {name}")
    issues_rel = norm_project_path(raw_issues, "file") if raw_issues else f"{rel}/issue-list.md"
    return rel, issues_rel


def close_task(task: str, count: bool = True, note: str = "") -> dict:
    """Close a task. Only a genuine pass increments tasks_done; manual close never does."""
    check_id(task, "task")
    data = {
        "task": task,
        "closedAt": now_iso(),
        "counted": bool(count),
        "note": note,
    }
    write_json_atomic(CLOSED_DIR / f"{task}.json", data)
    if count:
        assignment = read_json(ASSIGN_DIR / f"{task}.json") or {}
        owner = str(assignment.get("window", ""))
        staff = core.read_json(core.STAFF_FILE) or {"staff": []}
        for rec in staff.get("staff", []):
            if isinstance(rec, dict) and owner and rec.get("window") == owner:
                rec["tasks_done"] = int(rec.get("tasks_done", 0)) + 1
                rec["last_task"] = task
                rec["last_ts"] = now_iso()
        write_json_atomic(core.STAFF_FILE, staff)
    (ACK_DIR / f"{task}.json").unlink(missing_ok=True)
    if count and owner:
        set_window_state(owner, "idle", task="")
    append_event("task_closed", task=task, counted=bool(count), note=note)
    return data


def _require_assigned_delivery(task: str, round_no: int, window: str | None) -> str:
    """Validate dispatcher rules unless --standalone is used."""
    assignment = read_json(ASSIGN_DIR / f"{task}.json")
    if not isinstance(assignment, dict):
        raise MwoError(f"no assignment for task {task}; ask the director to assign it (or use --standalone)")
    ack = read_json(ACK_DIR / f"{task}.json")
    if not isinstance(ack, dict):
        raise MwoError(f"task {task} has not been acknowledged; run dispatch ack first")
    target = str(assignment.get("window", ""))
    if window and window != target:
        raise MwoError(f"delivery window mismatch: assigned to {target}, got {window}")
    if round_no > 1 and not rework_assign_path(task, round_no).is_file():
        raise MwoError(f"round {round_no} requires a director-issued rework-assign signal")
    return target


def cmd_deliver(args) -> int:
    task = check_id(args.task, "task")
    round_no = check_round(args.round)
    window = args.window or (None if args.standalone else _require_assigned_delivery(task, round_no, None))
    path = delivery_path(task, round_no)
    if path.is_file() and not args.force and not conclusion_path(task, round_no).is_file():
        raise MwoError(f"delivery already exists for round {round_no}; use --force to update before conclusion")
    if conclusion_path(task, round_no).is_file():
        raise MwoError(f"round {round_no} already concluded; start a new round after rework assignment")
    if round_no > 1:
        prev = read_json(conclusion_path(task, round_no - 1))
        if not isinstance(prev, dict) or prev.get("verdict") != "fail":
            raise MwoError("round N>1 requires the previous round to have concluded fail")
    data = {
        "type": "delivery",
        "task": task,
        "window": window or "",
        "round": round_no,
        "ts": now_iso(),
        "summary": args.summary or "",
        "request": args.request or "",
        "rollback": args.rollback or "",
        "tags": [t.strip() for t in (args.tags or "").split(",") if t.strip()],
    }
    write_json_atomic(path, data)
    if window:
        set_window_state(window, "in_review", task=task, round=round_no)
        (RUN_DIR / f"working-{window}.json").unlink(missing_ok=True)
    emit(f"DELIVERED task={task} round={round_no} window={data['window']}")
    append_event("delivery", task=task, round=round_no, window=data["window"])
    return 0


def cmd_conclude(args) -> int:
    task = check_id(args.task, "task")
    round_no = check_round(args.round)
    verdict = args.verdict
    if not delivery_path(task, round_no).is_file():
        raise MwoError(f"cannot conclude before delivery-r{round_no}.json exists")
    if conclusion_path(task, round_no).is_file():
        raise MwoError(f"conclusion for round {round_no} already exists; conclusions are write-once")
    p0, p1, p2 = int(args.p0), int(args.p1), int(args.p2)
    if min(p0, p1, p2) < 0:
        raise MwoError("issue counts must be >= 0")
    if verdict == "pass":
        if p0 or p1:
            raise MwoError("pass requires p0=0 and p1=0")
        if not args.report_dir:
            raise MwoError("pass requires --report-dir containing review-report.md and issue-list.md")
        report_rel, issues_rel = check_review_artifacts(args.report_dir, args.issues)
    else:
        if p0 + p1 == 0 and not (args.reason or "").strip():
            raise MwoError("fail requires p0>0, p1>0 or --reason")
        report_rel, issues_rel = (args.report_dir or ""), (args.issues or "")
    data = {
        "type": "conclusion",
        "task": task,
        "round": round_no,
        "reviewer": args.reviewer or "code-reviewer",
        "verdict": verdict,
        "p0": p0,
        "p1": p1,
        "p2": p2,
        "reason": args.reason or "",
        "reportDir": report_rel,
        "issues": issues_rel,
        "ts": now_iso(),
    }
    write_json_atomic(conclusion_path(task, round_no), data)
    emit(f"CONCLUSION_WRITTEN task={task} round={round_no} verdict={verdict} p0={p0} p1={p1} p2={p2}")
    append_event("conclusion", task=task, round=round_no, verdict=verdict, reviewer=data["reviewer"])
    if verdict == "fail":
        write_json_atomic(
            rework_request_path(task, round_no),
            {
                "type": "rework_request",
                "task": task,
                "failedRound": round_no,
                "p0": p0,
                "p1": p1,
                "reason": args.reason or "",
                "issues": issues_rel,
                "ts": now_iso(),
            },
        )
        emit(f"REWORK_REQUESTED task={task} round={round_no}")
        append_event("rework_requested", task=task, round=round_no)
    else:
        preset = active_preset_config()
        # Only auto-close when no further gate (QA or assistant) is configured.
        if not (preset.get("qa_reviewer") or preset.get("assistant")):
            close_task(task, count=True, note="review pass")
            emit(f"TASK_CLOSED task={task} counted=True")
    return 0


def cmd_qa_review(args) -> int:
    """Implementation-level review: browser/UI or runtime verification with evidence."""
    task = check_id(args.task, "task")
    round_no = check_round(args.round)
    result = args.result
    if not conclusion_path(task, round_no).is_file():
        raise MwoError("qa review requires a code-review pass conclusion for this round")
    if result == "fail" and not args.evidence:
        raise MwoError("qa fail requires --evidence pointing to a directory of screenshots/logs")
    evidence_rel = norm_project_path(args.evidence, "dir") if args.evidence else ""
    path = qa_pass_path(task, round_no) if result == "pass" else qa_reject_path(task, round_no)
    if path.is_file():
        raise MwoError("qa review for this round already exists")
    data = {
        "type": "qa_" + result,
        "task": task,
        "round": round_no,
        "result": result,
        "scope": "implementation_only",
        "evidence": evidence_rel,
        "reason": args.reason or "",
        "reviewer": args.reviewer or "qa-reviewer",
        "ts": now_iso(),
    }
    write_json_atomic(path, data)
    if result == "fail":
        write_json_atomic(
            review_return_path(task, round_no),
            {"type": "review_return", "task": task, "round": round_no, "source": "qa-reviewer",
             "evidence": evidence_rel, "reason": args.reason or "", "ts": now_iso()},
        )
        write_json_atomic(
            rework_request_path(task, round_no),
            {"type": "rework_request", "task": task, "failedRound": round_no, "scope": "implementation_only",
             "evidence": evidence_rel, "reason": args.reason or "", "ts": now_iso()},
        )
        emit(f"QA_REJECTED task={task} round={round_no} -> review-return")
        append_event("qa_rejected", task=task, round=round_no)
    else:
        emit(f"QA_PASSED task={task} round={round_no}")
        append_event("qa_passed", task=task, round=round_no)
    return 0


def cmd_accept(args) -> int:
    """Final evidence check before the director confirms closure."""
    task = check_id(args.task, "task")
    round_no = check_round(args.round)
    result = args.result
    if result == "pass" and not active_preset_config().get("assistant"):
        raise MwoError("acceptance is not enabled in the active preset")
    path = acceptance_path(task, round_no)
    if path.is_file():
        raise MwoError("acceptance for this round already exists")
    data = {
        "type": "acceptance",
        "task": task,
        "round": round_no,
        "result": result,
        "reviewer": args.reviewer or "assistant",
        "reason": args.reason or "",
        "ts": now_iso(),
    }
    write_json_atomic(path, data)
    if result == "fail":
        write_json_atomic(
            review_return_path(task, round_no),
            {"type": "review_return", "task": task, "round": round_no, "source": "assistant",
             "reason": args.reason or "", "ts": now_iso()},
        )
        write_json_atomic(
            rework_request_path(task, round_no),
            {"type": "rework_request", "task": task, "failedRound": round_no, "scope": "implementation_only",
             "reason": args.reason or "", "ts": now_iso()},
        )
        emit(f"ACCEPTANCE_REJECTED task={task} round={round_no}")
        append_event("acceptance_rejected", task=task, round=round_no)
    else:
        emit(f"ACCEPTANCE_PASSED task={task} round={round_no} (awaiting director confirm)")
        append_event("acceptance_passed", task=task, round=round_no)
    return 0


def cmd_rework_assign(args) -> int:
    """Director consumes a rework request and assigns the next round explicitly."""
    task = check_id(args.task, "task")
    failed_round = check_round(args.round)
    target = check_id(args.window, "window")
    if not rework_request_path(task, failed_round).is_file():
        raise MwoError(f"no rework request for round {failed_round}")
    next_round = failed_round + 1
    path = rework_assign_path(task, next_round)
    if path.is_file():
        raise MwoError(f"rework assignment for round {next_round} already exists")
    write_json_atomic(
        path,
        {"type": "rework_assign", "task": task, "targetRound": next_round,
         "fromRound": failed_round, "window": target, "note": args.note or "", "ts": now_iso()},
    )
    assignment = ASSIGN_DIR / f"{task}.json"
    data = read_json(assignment)
    if isinstance(data, dict):
        previous = str(data.get("window", ""))
        data["window"] = target
        data["round"] = next_round
        data["reworkRound"] = next_round
        write_json_atomic(assignment, data)
        if previous and previous != target and get_window_state(previous).get("task") == task:
            set_window_state(previous, "idle", task="")
    (ACK_DIR / f"{task}.json").unlink(missing_ok=True)
    set_window_state(target, "assigned", task=task, round=next_round)
    emit(f"REWORK_ASSIGNED task={task} round={next_round} window={target}")
    append_event("rework_assigned", task=task, round=next_round, window=target)
    return 0


def _wait_loop(lock_name: str, predicate, line_formatter, timeout: int, poll: int, retire_flag: str = "") -> int:
    lock_path = core.acquire_lock(lock_name, force=True)
    start = time.monotonic()
    try:
        while True:
            guard_lock(lock_name, lock_path)
            if retire_flag and (RUN_DIR / retire_flag).is_file():
                emit(f"RETIRED lock={lock_name}")
                return 0
            found = predicate()
            if found is not None:
                emit(line_formatter(found))
                return 0
            if timeout > 0 and time.monotonic() - start >= timeout:
                emit("TIMEOUT")
                return 3
            time.sleep(poll)
    finally:
        release_lock(lock_name, lock_path)


def _pending_delivery(task: str | None):
    dirs = [task_dir(task)] if task else (
        [p for p in sorted(SIGNAL_DIR.iterdir()) if p.is_dir()] if SIGNAL_DIR.is_dir() else []
    )
    for d in dirs:
        for path in sorted(d.glob("delivery-r*.json")):
            match = re.fullmatch(r"delivery-r(\d+)\.json", path.name)
            if not match:
                continue
            r = int(match.group(1))
            if (d / f"conclusion-r{r}.json").is_file():
                continue
            data = read_json(path)
            if isinstance(data, dict):
                return data
    return None


def cmd_wait_delivery(args) -> int:
    fmt = lambda d: (
        f"DELIVERY task={d.get('task')} round={d.get('round')} file={delivery_path(d['task'], d['round']).name} "
        f"request={d.get('request', '')} summary={d.get('summary', '')}"
    )
    return _wait_loop(
        "wait-delivery-any.lock",
        lambda: _pending_delivery(args.task),
        fmt,
        args.timeout,
        args.poll,
        retire_flag=RETARD,
    )


def cmd_wait_conclusion(args) -> int:
    check_round(args.round)
    path = conclusion_path(check_id(args.task, "task"), args.round)
    fmt = lambda d: (
        f"CONCLUSION task={d['task']} round={d['round']} verdict={d['verdict']} "
        f"reportDir={d.get('reportDir', '')} issues={d.get('issues', '')} reason={d.get('reason', '')}"
    )
    return _wait_loop(
        f"wait-conclusion-{args.task}-r{args.round}.lock",
        lambda: read_json(path),
        fmt,
        args.timeout,
        args.poll,
    )


def _signal_dirs(task: str | None) -> list[Path]:
    if task:
        return [task_dir(task)]
    return [p for p in sorted(SIGNAL_DIR.iterdir()) if p.is_dir()] if SIGNAL_DIR.is_dir() else []


def _first_signal(task: str | None, pattern: str):
    for d in _signal_dirs(task):
        for p in sorted(d.glob(pattern)):
            data = read_json(p)
            if isinstance(data, dict):
                return data
    return None


def cmd_wait_qa_review(args) -> int:
    fmt = lambda d: f"QA_REVIEW task={d['task']} round={d['round']} result={d['result']} evidence={d.get('evidence', '')}"
    return _wait_loop("wait-qa-any.lock", lambda: _first_signal(args.task, "qa-*-r*.json"),
                      fmt, args.timeout, args.poll)


def cmd_wait_review_return(args) -> int:
    fmt = lambda d: f"RETURN_REVIEW task={d['task']} round={d['round']} source={d.get('source', '')}"
    return _wait_loop("wait-review-return.lock", lambda: _first_signal(args.task, "review-return-r*.json"),
                      fmt, args.timeout, args.poll)


def cmd_wait_acceptance(args) -> int:
    fmt = lambda d: f"ACCEPTANCE task={d['task']} round={d['round']} result={d['result']}"
    return _wait_loop("wait-acceptance-any.lock", lambda: _first_signal(args.task, "acceptance-r*.json"),
                      fmt, args.timeout, args.poll)


def issue_batch_dir(batch: str) -> Path:
    return ISSUE_DIR / check_id(batch, "batch")


def cmd_issue_add(args) -> int:
    batch = issue_batch_dir(args.batch)
    batch.mkdir(parents=True, exist_ok=True)
    kind = args.kind
    if kind not in ISSUE_KINDS:
        raise MwoError(f"kind must be one of {ISSUE_KINDS}")
    record = {
        "kind": kind,
        "text": args.text,
        "source": args.source or "user",
        "evidence": args.evidence or "",
        "ts": now_iso(),
    }
    with (batch / "items.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(__import__("json").dumps(record, ensure_ascii=False) + "\n")
    emit(f"ISSUE_ADDED batch={args.batch} kind={kind}")
    return 0


def cmd_issue_digest(args) -> int:
    batch = issue_batch_dir(args.batch)
    items_path = batch / "items.jsonl"
    if not items_path.is_file():
        raise MwoError(f"no items in batch {args.batch}")
    import json

    items = [json.loads(ln) for ln in items_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    digest = {"batch": args.batch, "title": args.title or args.batch, "count": len(items),
              "items": items, "ts": now_iso(), "confirmed": False}
    write_json_atomic(batch / "digest-pending.json", digest)
    emit(f"ISSUE_DIGEST batch={args.batch} count={len(items)} (awaiting user confirmation)")
    return 0


def cmd_issue_confirm(args) -> int:
    batch = issue_batch_dir(args.batch)
    pending = read_json(batch / "digest-pending.json")
    if not isinstance(pending, dict):
        raise MwoError("digest missing; run issue-digest first")
    pending["confirmed"] = True
    pending["confirmedBy"] = args.confirmed_by
    pending["note"] = args.note or ""
    pending["confirmedAt"] = now_iso()
    write_json_atomic(batch / "digest-confirmed.json", pending)
    emit(f"ISSUE_CONFIRMED batch={args.batch} by={args.confirmed_by}")
    return 0


def cmd_issue_push(args) -> int:
    batch = issue_batch_dir(args.batch)
    if not (batch / "digest-confirmed.json").is_file():
        raise MwoError("issue-push requires explicit user confirmation (digest-confirmed.json)")
    if (batch / "pushed.json").is_file():
        raise MwoError("batch already pushed; push is idempotent-once")
    write_json_atomic(batch / "pushed.json", {"batch": args.batch, "ts": now_iso()})
    append_event("issue_summary_confirmed", batch=args.batch)
    emit(f"ISSUE_PUSHED batch={args.batch}")
    return 0


def cmd_wait_issue(args) -> int:
    def predicate():
        for event in reversed(core.read_events()):
            if event.get("event") == "issue_summary_confirmed":
                return event
        return None

    return _wait_loop(
        "wait-issue-any.lock",
        predicate,
        lambda e: f"ISSUE_SUMMARY batch={e.get('batch', '')} ts={e.get('ts', '')}",
        args.timeout,
        args.poll,
    )


def cmd_status(args) -> int:
    emit(f"ROOT={core.ROOT} STATE={core.STATE_DIR}")
    emit(f"PRESET={active_preset_config().get('name', '(none)')}")
    tasks = sorted({p.name for p in SIGNAL_DIR.iterdir() if p.is_dir()}) if SIGNAL_DIR.is_dir() else []
    for task in tasks:
        for p in sorted(task_dir(task).glob("*.json")):
            data = read_json(p)
            if isinstance(data, dict):
                summary = data.get("verdict") or data.get("result") or data.get("summary") or ""
                emit(f"SIGNAL {task}/{p.name} {summary}")
    for assignment in sorted(ASSIGN_DIR.glob("*.json")) if ASSIGN_DIR.is_dir() else []:
        data = read_json(assignment)
        if isinstance(data, dict):
            emit(f"ASSIGNMENT {assignment.stem} -> {data.get('window')} ack={(ACK_DIR / assignment.name).is_file()} "
                 f"closed={(CLOSED_DIR / assignment.name).is_file()}")
    for lock in sorted(RUN_DIR.glob("*.lock")) if RUN_DIR.is_dir() else []:
        emit(f"LOCK {lock.name} pid={core.read_lock_pid(lock)} alive={core.lock_is_alive(lock)}")
    return 0


def cmd_clean_lock(args) -> int:
    removed = 0
    for lock in sorted(RUN_DIR.glob("*.lock")) if RUN_DIR.is_dir() else []:
        lock.unlink(missing_ok=True)
        removed += 1
    emit(f"CLEAN_LOCK removed={removed} (only run when no wait process is alive; see watchdog)")
    return 0
