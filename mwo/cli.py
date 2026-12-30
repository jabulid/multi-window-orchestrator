#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unified command line: python -m mwo <group> <command> [options]."""
from __future__ import annotations

import argparse
import sys

from . import core, dispatch, preset, signals, watchdog


def _role_common(p: argparse.ArgumentParser, task: bool = True, role: bool = False) -> None:
    if task:
        p.add_argument("--task", required=True, help="task id (2-40 ASCII letters/digits/_/-)")
    p.add_argument("--poll", type=int, default=core.DEFAULT_POLL, help=f"poll interval seconds (default {core.DEFAULT_POLL})")
    p.add_argument("--timeout", type=int, default=0, help="wait timeout seconds, 0 = forever")
    if role:
        p.add_argument("--reviewer", default="", help="reviewer window id")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mwo", description="Multi-window orchestration over plain files")
    sub = parser.add_subparsers(dest="group", required=True)

    # ── staff / presets ────────────────────────────────────────────────────
    p = sub.add_parser("preset", help="inspect or apply a window preset")
    p.add_argument("--list", action="store_true")
    p.add_argument("--apply", metavar="NAME")
    p.add_argument("--reset-counters", action="store_true")
    p.set_defaults(func=lambda a: _preset(a))

    p = sub.add_parser("staff", help="manage the worker roster")
    p.add_argument("--add", help="comma-separated worker ids, e.g. worker-1,worker-2")
    p.add_argument("--status", default="active", choices=dispatch.STAFF_STATUSES)
    p.add_argument("--max-tasks", type=int, default=core.DEFAULT_MAX_TASKS)
    p.add_argument("--list", action="store_true")
    p.add_argument("--promote", metavar="WORKER")
    p.add_argument("--retire", metavar="WORKER")
    p.add_argument("--set-max-tasks", metavar="WORKER")
    p.add_argument("--max-value", type=int, default=None)
    p.set_defaults(func=dispatch.cmd_staff)

    # ── director ───────────────────────────────────────────────────────────
    p = sub.add_parser("assign", help="director assigns a task to an active worker")
    p.add_argument("--task", required=True)
    p.add_argument("--window", required=True)
    p.add_argument("--pack", required=True, help="task brief path inside the project")
    p.add_argument("--title", default="")
    p.set_defaults(func=dispatch.cmd_assign)

    p = sub.add_parser("ack", help="worker acknowledges an assignment")
    p.add_argument("--window", required=True)
    p.add_argument("--task", required=True)
    p.set_defaults(func=dispatch.cmd_ack)

    p = sub.add_parser("wait-assignment", help="worker waits for an assignment (background)")
    p.add_argument("--window", required=True)
    p.add_argument("--poll", type=int, default=core.DEFAULT_POLL)
    p.add_argument("--timeout", type=int, default=0)
    p.set_defaults(func=dispatch.cmd_wait_assignment)

    p = sub.add_parser("wait-event", help="director waits for new events (background)")
    p.add_argument("--poll", type=int, default=core.DEFAULT_POLL)
    p.add_argument("--timeout", type=int, default=600)
    p.add_argument("--no-auto-recover", action="store_true")
    p.set_defaults(func=dispatch.cmd_wait_event)

    p = sub.add_parser("accept-confirm", help="director confirms acceptance and closes a task")
    p.add_argument("--task", required=True)
    p.add_argument("--round", type=int, default=0)
    p.set_defaults(func=dispatch.cmd_accept_confirm)

    p = sub.add_parser("close", help="director manually closes a task (does not count as done)")
    p.add_argument("--task", required=True)
    p.add_argument("--note", default="")
    p.set_defaults(func=dispatch.cmd_close)

    p = sub.add_parser("retire-approve", help="director approves a retire/overtime request")
    p.add_argument("--window", required=True)
    p.add_argument("--decision", required=True, choices=("retire", "overtime"))
    p.add_argument("--max-tasks", type=int, default=None)
    p.set_defaults(func=dispatch.cmd_retire_approve)

    p = sub.add_parser("preflight", help="check roster and standby locks before submitting")
    p.set_defaults(func=dispatch.cmd_preflight)

    p = sub.add_parser("presence", help="show all window states at a glance")
    p.add_argument("--warn-minutes", type=float, default=dispatch.WARN_MINUTES)
    p.set_defaults(func=dispatch.cmd_presence)

    p = sub.add_parser("auto-recover", help="reassign un-acked tasks from offline windows")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=dispatch.cmd_auto_recover)

    p = sub.add_parser("events", help="tail the event log")
    p.add_argument("--tail", type=int, default=30)
    p.set_defaults(func=dispatch.cmd_events)

    # ── delivery & review ──────────────────────────────────────────────────
    p = sub.add_parser("deliver", help="worker submits a delivery signal")
    _role_common(p)
    p.add_argument("--round", type=int, required=True)
    p.add_argument("--window", default="")
    p.add_argument("--request", default="", help="review request document path")
    p.add_argument("--summary", default="")
    p.add_argument("--rollback", default="")
    p.add_argument("--tags", default="", help="comma-separated tags for policy hooks")
    p.add_argument("--force", action="store_true")
    p.add_argument("--standalone", action="store_true", help="allow delivery without a dispatcher assignment")
    p.set_defaults(func=signals.cmd_deliver)

    p = sub.add_parser("conclude", help="code reviewer writes a write-once conclusion")
    _role_common(p, role=True)
    p.add_argument("--round", type=int, required=True)
    p.add_argument("--verdict", required=True, choices=("pass", "fail"))
    p.add_argument("--p0", type=int, default=0)
    p.add_argument("--p1", type=int, default=0)
    p.add_argument("--p2", type=int, default=0)
    p.add_argument("--report-dir", default="", help="directory containing review-report.md and issue-list.md")
    p.add_argument("--issues", default="")
    p.add_argument("--reason", default="")
    p.set_defaults(func=signals.cmd_conclude)

    p = sub.add_parser("qa-review", help="implementation/QA reviewer records pass or fail with evidence")
    _role_common(p, role=True)
    p.add_argument("--round", type=int, required=True)
    p.add_argument("--result", required=True, choices=("pass", "fail"))
    p.add_argument("--evidence", default="", help="required on fail: project-relative evidence directory")
    p.add_argument("--reason", default="")
    p.set_defaults(func=signals.cmd_qa_review)

    p = sub.add_parser("accept", help="assistant checks evidence before director confirmation")
    _role_common(p, role=True)
    p.add_argument("--round", type=int, required=True)
    p.add_argument("--result", required=True, choices=("pass", "fail"))
    p.add_argument("--reason", default="")
    p.set_defaults(func=signals.cmd_accept)

    p = sub.add_parser("rework-assign", help="director explicitly assigns the next round after a fail")
    p.add_argument("--task", required=True)
    p.add_argument("--round", type=int, required=True, help="failed round number")
    p.add_argument("--window", required=True)
    p.add_argument("--note", default="")
    p.set_defaults(func=signals.cmd_rework_assign)

    # ── wait loops ─────────────────────────────────────────────────────────
    for name, func, help_text in (
        ("wait-delivery", signals.cmd_wait_delivery, "code reviewer waits for a pending delivery"),
        ("wait-conclusion", signals.cmd_wait_conclusion, "worker waits for a round conclusion"),
        ("wait-qa-review", signals.cmd_wait_qa_review, "assistant/QA waits for a QA result"),
        ("wait-review-return", signals.cmd_wait_review_return, "code reviewer waits for an implementation return"),
        ("wait-acceptance", signals.cmd_wait_acceptance, "director waits for an acceptance result"),
        ("wait-issue", signals.cmd_wait_issue, "issue assistant waits for a confirmed digest"),
    ):
        p = sub.add_parser(name, help=help_text)
        _role_common(p, task=(name != "wait-issue"))
        if name == "wait-conclusion":
            p.add_argument("--round", type=int, required=True)
        p.set_defaults(func=func)

    # ── issue channel ──────────────────────────────────────────────────────
    p = sub.add_parser("issue-add", help="add a user-reported issue or requirement")
    p.add_argument("--batch", required=True)
    p.add_argument("--kind", required=True, choices=signals.ISSUE_KINDS)
    p.add_argument("--text", required=True)
    p.add_argument("--source", default="user")
    p.add_argument("--evidence", default="")
    p.set_defaults(func=signals.cmd_issue_add)

    p = sub.add_parser("issue-digest", help="build a digest awaiting explicit user confirmation")
    p.add_argument("--batch", required=True)
    p.add_argument("--title", default="")
    p.set_defaults(func=signals.cmd_issue_digest)

    p = sub.add_parser("issue-confirm", help="record user confirmation (hard gate)")
    p.add_argument("--batch", required=True)
    p.add_argument("--confirmed-by", required=True)
    p.add_argument("--note", default="")
    p.set_defaults(func=signals.cmd_issue_confirm)

    p = sub.add_parser("issue-push", help="emit issue_summary_confirmed for the director")
    p.add_argument("--batch", required=True)
    p.set_defaults(func=signals.cmd_issue_push)

    # ── ops ────────────────────────────────────────────────────────────────
    p = sub.add_parser("status", help="print signals, assignments and locks")
    p.set_defaults(func=signals.cmd_status)

    p = sub.add_parser("clean-lock", help="remove all PID locks (only when no wait process is alive)")
    p.set_defaults(func=signals.cmd_clean_lock)

    p = sub.add_parser("watchdog", help="inspect locks against live processes")
    p.add_argument("--clean", action="store_true", help="remove locks whose PID is dead")
    p.add_argument("--kill", action="store_true", help="list python processes for manual review")
    p.set_defaults(func=watchdog.run)

    return parser


def _preset(args) -> int:
    if args.list:
        cfg = core.load_presets()
        for name, item in sorted(cfg.get("presets", {}).items()):
            roles = ",".join(
                k for k in ("code_reviewer", "qa_reviewer", "assistant", "issue_assistant", "director")
                if item.get(k)
            )
            core.emit(f"PRESET {name} active={name == cfg.get('active_preset')} "
                      f"workers={len(item.get('workers', []))} roles={roles}")
        return 0
    if args.apply:
        preset.apply_preset(args.apply, args.reset_counters)
        return 0
    raise core.MwoError("specify --list or --apply NAME")


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        code = args.func(args)
    except core.MwoError as exc:
        core.err(str(exc))
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
    sys.exit(code or 0)


if __name__ == "__main__":
    main()
