#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end self-test of the file-signal loop, dispatch and safety gates.

Run: python -m unittest discover -s tests -v
Everything happens inside a temporary root; no real state is touched.
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

_TMP = tempfile.mkdtemp(prefix="mwo-test-")
os.environ["MWO_ROOT"] = _TMP
os.environ["MWO_STATE"] = str(Path(_TMP) / ".mwo")
(Path(_TMP) / "config").mkdir(parents=True, exist_ok=True)
shutil.copyfile(REPO / "config" / "presets.json", Path(_TMP) / "config" / "presets.json")

from mwo import core, dispatch, preset, signals  # noqa: E402


class Namespace:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


def make_report_dir(task: str, round_no: int) -> str:
    d = signals.default_report_dir(task, round_no)
    d.mkdir(parents=True, exist_ok=True)
    (d / "review-report.md").write_text("# Review report\n", encoding="utf-8")
    (d / "issue-list.md").write_text("# Issue list\n", encoding="utf-8")
    return core.rel(d)


class OrchestratorLoopTest(unittest.TestCase):
    def setUp(self):
        for sub in ("signals", "run", "dispatch"):
            p = core.STATE_DIR / sub
            if p.exists():
                shutil.rmtree(p)
        core.STAFF_FILE.unlink(missing_ok=True)
        (Path(_TMP) / "briefs").mkdir(parents=True, exist_ok=True)
        (Path(_TMP) / "briefs" / "task.md").write_text("# Task brief\n", encoding="utf-8")
        preset.apply_preset("minimal", True)

    def test_full_rework_and_pass_loop(self):
        task = "demo-01"
        self.assertEqual(dispatch.cmd_assign(Namespace(task=task, window="worker-1",
                                                      pack="briefs/task.md", title="Demo")), 0)
        self.assertEqual(dispatch.cmd_ack(Namespace(task=task, window="worker-1")), 0)
        self.assertEqual(signals.cmd_deliver(Namespace(task=task, round=1, window="", request="",
                                                       summary="first attempt", rollback="", tags="",
                                                       force=False, standalone=False)), 0)

        report1 = make_report_dir(task, 1)
        base = dict(task=task, round=1, p0=0, p1=1, p2=0, report_dir=report1,
                    issues="", reviewer="code-reviewer")
        with self.assertRaises(core.MwoError):
            signals.cmd_conclude(Namespace(**base, verdict="pass", reason=""))
        self.assertEqual(signals.cmd_conclude(Namespace(**base, verdict="fail", reason="needs fix")), 0)
        with self.assertRaises(core.MwoError):
            signals.cmd_conclude(Namespace(**base, verdict="fail", reason="duplicate"))
        with self.assertRaises(core.MwoError):
            signals.cmd_deliver(Namespace(task=task, round=2, window="", request="", summary="",
                                          rollback="", tags="", force=False, standalone=False))

        self.assertEqual(signals.cmd_rework_assign(Namespace(task=task, round=1, window="worker-2", note="")), 0)
        self.assertEqual(dispatch.cmd_ack(Namespace(task=task, window="worker-2")), 0)
        self.assertEqual(signals.cmd_deliver(Namespace(task=task, round=2, window="", request="",
                                                       summary="fixed", rollback="", tags="",
                                                       force=False, standalone=False)), 0)

        report2 = make_report_dir(task, 2)
        self.assertEqual(signals.cmd_conclude(Namespace(task=task, round=2, verdict="pass", p0=0, p1=0,
                                                        p2=1, report_dir=report2, issues="", reason="",
                                                        reviewer="code-reviewer")), 0)
        self.assertTrue((dispatch.closed_path(task)).is_file())
        self.assertEqual(core.read_json(core.STAFF_FILE)["staff"][1]["tasks_done"], 1)
        self.assertEqual(dispatch.get_window_state("worker-2")["state"], "idle")

    def test_wait_delivery_and_conclusion_predicates(self):
        pending = signals._pending_delivery("wait-01")
        self.assertIsNone(pending)
        signals.cmd_deliver(Namespace(task="wait-01", round=1, window="", request="", summary="hi",
                                      rollback="", tags="", force=False, standalone=True))
        self.assertEqual(signals._pending_delivery("wait-01")["summary"], "hi")
        self.assertEqual(signals._pending_delivery(None)["task"], "wait-01")

    def test_issue_channel_confirmation_gate(self):
        args = Namespace(batch="b1", kind="problem", text="broken button", source="user", evidence="")
        self.assertEqual(signals.cmd_issue_add(args), 0)
        self.assertEqual(signals.cmd_issue_digest(Namespace(batch="b1", title="Batch 1")), 0)
        with self.assertRaises(core.MwoError):
            signals.cmd_issue_push(Namespace(batch="b1"))
        self.assertEqual(signals.cmd_issue_confirm(Namespace(batch="b1", confirmed_by="owner", note="")), 0)
        self.assertEqual(signals.cmd_issue_push(Namespace(batch="b1")), 0)

    def test_stale_lock_guard(self):
        path = core.acquire_lock("guard-test.lock")
        path.unlink()
        with self.assertRaises(SystemExit) as ctx:
            core.guard_lock("guard-test.lock", path)
        self.assertEqual(ctx.exception.code, 0)

    def test_manual_close_does_not_count(self):
        task = "manual-01"
        dispatch.cmd_assign(Namespace(task=task, window="worker-1", pack="briefs/task.md", title=""))
        dispatch.cmd_ack(Namespace(task=task, window="worker-1"))
        dispatch.cmd_close(Namespace(task=task, note="cancelled"))
        self.assertEqual(core.read_json(core.STAFF_FILE)["staff"][0]["tasks_done"], 0)


if __name__ == "__main__":
    unittest.main()
