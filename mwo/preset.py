#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Apply a window preset to the worker roster.

Only updates `dispatch/staff.json` (with a timestamped backup). Runtime
assignments, signals and closed-task history are never touched.
"""
from __future__ import annotations

import argparse
from datetime import datetime

from . import core, dispatch
from .core import DISPATCH_DIR, DEFAULT_MAX_TASKS, emit, load_presets, write_json_atomic


def apply_preset(name: str, reset_counters: bool = False) -> None:
    cfg = load_presets()
    presets = cfg.get("presets", {})
    if name not in presets:
        raise core.MwoError(f"unknown preset: {name} (available: {', '.join(sorted(presets))})")
    preset = presets[name]
    workers = list(preset.get("workers", []))
    for w in workers:
        core.check_id(w, "worker")

    staff = dispatch.load_staff()
    backup = DISPATCH_DIR / f"staff.json.bak-preset-{datetime.now().astimezone().strftime('%Y%m%d-%H%M%S')}"
    write_json_atomic(backup, staff)

    existing = {str(rec.get("window")): rec for rec in staff.get("staff", []) if isinstance(rec, dict)}
    updated = []
    for w in workers:
        rec = dict(existing.get(w) or {
            "window": w, "status": "active", "max_tasks": DEFAULT_MAX_TASKS,
            "tasks_done": 0, "createdAt": core.now_iso(),
        })
        rec["status"] = "active"
        if reset_counters:
            rec["tasks_done"] = 0
            rec["max_tasks"] = DEFAULT_MAX_TASKS
        updated.append(rec)
    for w, rec in existing.items():
        if w not in workers:
            rec = dict(rec)
            rec["status"] = "retired"
            updated.append(rec)

    cfg["active_preset"] = name
    write_json_atomic(core.PRESET_FILE, cfg)
    write_json_atomic(core.STAFF_FILE, {"staff": updated, "preset": name})
    emit(f"PRESET_APPLIED name={name} workers={len(workers)} reset_counters={reset_counters} backup={backup.name}")
    dispatch.emit_roster_check({"staff": updated})


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync worker roster with a window preset")
    parser.add_argument("--list", action="store_true", help="list presets")
    parser.add_argument("--apply", metavar="NAME", help="apply a preset")
    parser.add_argument("--reset-counters", action="store_true", help="reset tasks_done and max_tasks")
    args = parser.parse_args()
    cfg = load_presets()
    if args.list:
        for name, preset in sorted(cfg.get("presets", {}).items()):
            emit(f"PRESET {name} active={name == cfg.get('active_preset')} "
                 f"workers={len(preset.get('workers', []))} roles="
                 + ",".join(k for k in ("code_reviewer", "qa_reviewer", "assistant", "issue_assistant", "director")
                            if preset.get(k)))
        return
    if args.apply:
        apply_preset(args.apply, args.reset_counters)
        return
    raise core.MwoError("specify --list or --apply NAME")


if __name__ == "__main__":
    main()
