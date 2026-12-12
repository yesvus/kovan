"""Hermetic tests for the inert dispatch planner in tools/kovan/controller.py."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from tools.kovan import controller

FIXTURE = Path(__file__).parent / "fixtures/controller_board.json"


def available_quota():
    return {
        "codex": {"five_hour": 10, "seven_day": 10},
        "antigravity": {"gemini-5h": 10, "gemini-weekly": 10},
        "opencode": {"five_hour": 10, "weekly": 10, "monthly": 10},
    }


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.items = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def run_plan(self, numbers=None, *, running=0, cap=8, tick_cap=10, quota=None, dry_run=True):
        items = [item for item in self.items if numbers is None or item["number"] in numbers]
        board = self.directory / "board.json"
        board.write_text(json.dumps(items), encoding="utf-8")
        argv = ["--board", str(board), "--running", str(running), "--cap", str(cap),
                "--tick-cap", str(tick_cap), "--quota", json.dumps(quota or {})]
        if dry_run:
            argv.append("--dry-run")
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = controller.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def plan(self, numbers=None, **kwargs):
        code, stdout, stderr = self.run_plan(numbers, **kwargs)
        self.assertEqual(code, 0, stderr)
        return json.loads(stdout)

    def test_ready_todo_is_dispatched_with_scope(self):
        plan = self.plan([101], quota=available_quota())
        self.assertEqual(plan["slots_free"], 8)
        self.assertEqual(plan["dispatch"], [{
            "repo": "example/app",
            "number": 101,
            "runner": "opencode",
            "model": "opencode-go/deepseek-v4.1-flash",
            "scope": (
                "runner: opencode\n"
                "model: opencode-go/deepseek-v4.1-flash\n"
                "allowed_files:\n"
                "  - tools/example.py\n"
                "acceptance:\n"
                "  - python -m unittest tests.test_example\n"
                "stop: acceptance fails\n"
                "commit: kovan: example change (#6)\n"
                "Refs example/app#101"
            ),
        }])
        scope = plan["dispatch"][0]["scope"]
        self.assertTrue(scope.startswith("runner: opencode\n"))
        self.assertTrue(scope.endswith("\nRefs example/app#101"))
        self.assertEqual(plan["skipped"], [])
        self.assertEqual(len(plan["idle"]), 7)
        self.assertEqual({row["reason"] for row in plan["idle"]}, {"no-ready"})

    def test_todo_board_order_is_kept(self):
        plan = self.plan([101, 102], cap=1, quota=available_quota())
        self.assertEqual([row["number"] for row in plan["dispatch"]], [102])

    def test_todo_before_backlog(self):
        plan = self.plan([101, 201], quota=available_quota())
        self.assertEqual([row["number"] for row in plan["dispatch"]], [101, 201])

    def test_backlog_is_ordered_by_priority_then_position(self):
        plan = self.plan([203, 202, 201, 121], quota=available_quota())
        self.assertEqual([row["number"] for row in plan["dispatch"]], [201, 202, 203, 121])

    def test_tier_only_scope_is_resolved(self):
        plan = self.plan([117], quota=available_quota())
        self.assertEqual(plan["dispatch"][0]["runner"], "opencode")
        self.assertEqual(plan["dispatch"][0]["model"], "opencode-go/deepseek-v4.1-flash")
        self.assertTrue(plan["dispatch"][0]["scope"].startswith("tier: entry\n"))

    def test_runner_without_model_is_skipped_even_with_tier(self):
        plan = self.plan([126])
        self.assertEqual(plan["dispatch"], [])
        self.assertEqual(plan["skipped"], [{
            "repo": "example/app",
            "number": 126,
            "reason": "incomplete runner/model in kovan-scope",
        }])

    def test_status_and_flags_are_skipped(self):
        plan = self.plan([104, 105, 106, 107, 108, 109, 110, 111])
        reasons = {row["number"]: row["reason"] for row in plan["skipped"]}
        self.assertEqual(reasons, {
            104: "status:triage",
            105: "status:waiting-human",
            106: "open-pr",
            107: "label:owner-decision",
            108: "label:risk:critical",
            109: "label:requires:billing",
            110: "label:area:secrets",
            111: "no-priority",
        })
        self.assertEqual(plan["dispatch"], [])

    def test_scope_blocks_are_validated(self):
        plan = self.plan([112, 113, 114, 124, 125, 123])
        reasons = {row["number"]: row["reason"] for row in plan["skipped"]}
        self.assertEqual(reasons, {
            112: "scope:missing",
            113: "scope:duplicate",
            114: "scope:missing-key:allowed_files",
            123: "unknown-runner:nope",
            124: "scope:missing-key:stop",
            125: "scope:missing-key:model",
        })

    def test_quota_blocked_runner_is_skipped(self):
        cases = [
            (115, {"codex": {"five_hour": 90, "seven_day": 10}}, "quota:codex"),
            (116, {"antigravity": {"gemini-5h": 90, "gemini-weekly": 10}}, "quota:antigravity"),
        ]
        for number, quota, reason in cases:
            with self.subTest(number=number):
                plan = self.plan([number], quota=quota)
                self.assertEqual(plan["dispatch"], [])
                self.assertEqual(plan["skipped"][0]["reason"], reason)
                self.assertEqual({row["reason"] for row in plan["idle"]}, {reason})

    def test_empty_quota_prevents_dispatch(self):
        plan = self.plan([101], quota={})
        self.assertEqual(plan["dispatch"], [])
        self.assertEqual(plan["skipped"][0]["reason"], "quota:opencode")

    def test_tick_cap_leaves_cap_idle_slots(self):
        plan = self.plan([101, 102, 122], cap=4, tick_cap=2, quota=available_quota())
        self.assertEqual(plan["slots_free"], 2)
        self.assertEqual([row["number"] for row in plan["dispatch"]], [102, 101])
        self.assertEqual(plan["idle"], [{"slot": 3, "reason": "cap"}, {"slot": 4, "reason": "cap"}])

    def test_running_at_cap_dispatches_nothing(self):
        plan = self.plan([101], running=8, cap=8)
        self.assertEqual(plan["slots_free"], 0)
        self.assertEqual(plan["dispatch"], [])
        self.assertEqual(plan["idle"], [])

    def test_without_dry_run_is_refused(self):
        code, stdout, stderr = self.run_plan([101], dry_run=False)
        self.assertNotEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertIn("Owner step", stderr)


if __name__ == "__main__":
    unittest.main()
