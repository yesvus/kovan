"""Exercise Kovan usage, tier and task-class recording (#2254)."""

import json
import os
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

from test_kovan_run_job import AREA_LABELS, SCRIPT, KovanRunJobMixin


class KovanRunJobUsageTest(KovanRunJobMixin):
    def test_records_usage_tier_wall_time_and_task_class(self):
        result, *_ = self.run_job(
            "success", model="opencode-go/claude-haiku-5-5-high", task_class="code",
            pr_label_writes=AREA_LABELS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        kpi = self.last_kpi
        self.assertIsInstance(kpi["wall_seconds"], int)
        self.assertGreaterEqual(kpi["wall_seconds"], 0)
        self.assertEqual(kpi["tier"], "mechanical")
        self.assertEqual(kpi["task_class"], "code")
        self.assertIsNone(kpi["tokens_in"])
        self.assertIsNone(kpi["tokens_out"])
        self.assertEqual(kpi["tokens_reason"], "not_reported")
        self.assertEqual(kpi["quota_delta"], {})
        self.assertEqual(
            {key: kpi["usage"][key] for key in ("runner", "status", "sessions")},
            {"runner": "codex", "status": "not_found", "sessions": 0},
        )

    def test_records_null_usage_without_helper_and_unknown_task_class(self):
        # The batch copy has neither helper module, so usage and tier are null.
        result, *_ = self.run_job("success", installed=True, task_class="chat",
                                  pr_label_writes=AREA_LABELS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIsNone(self.last_kpi["usage"])
        self.assertIsNone(self.last_kpi["tier"])
        self.assertIsNone(self.last_kpi["task_class"])

    def test_records_routing_task_class_and_override_in_start_and_outcomes(self):
        for task_class in ("exact-spec", "override"):
            with self.subTest(task_class=task_class):
                result, *_ = self.run_job(
                    "success", task_class=task_class, pr_label_writes=AREA_LABELS,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.last_kpi["task_class"], task_class)
                start_lines = [line for line in self.last_events if " start " in line]
                self.assertEqual(len(start_lines), 1, self.last_events)
                self.assertIn(f"class={task_class}", start_lines[0])


class KovanRecordIsolationTest(unittest.TestCase):
    """record() must load its helpers from the tools directory, not the cwd."""

    def setUp(self):
        self.record_fn = SCRIPT.with_name("accounting.sh").read_text(encoding="utf-8")
        self.assertEqual(self.record_fn.count("python3 -I"), 3)

    def run_record(self, record_fn, tool_dir=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        if tool_dir is None:
            tool_dir = SCRIPT.parent
        # The worker can write its worktree, so plant helpers that would be
        # imported from the cwd without isolation.
        worktree = root / "wt"
        worktree.mkdir()
        marker = root / "marker"
        planted = {
            "job_usage.py": (
                "import os\n"
                "from pathlib import Path\n"
                "Path(os.environ['MARKER']).write_text('job_usage')\n"
                "def job_usage(*args):\n"
                "    return {'planted': True}\n"
            ),
            "tiers.py": (
                "import os\n"
                "from pathlib import Path\n"
                "Path(os.environ['MARKER']).write_text('tiers')\n"
                "def tier_for(model):\n"
                "    return 'planted'\n"
            ),
        }
        for name, text in planted.items():
            (worktree / name).write_text(text, encoding="utf-8")
        batch = root / "batch"
        batch.mkdir()
        (batch / "job1").mkdir()
        home = root / "home"
        home.mkdir()
        driver = root / "record.sh"
        driver.write_text(
            "set -uo pipefail\n"
            + "".join(
                f"{name}={shlex.quote(str(value))}\n"
                for name, value in (
                    ("J", batch),
                    ("d", batch / "job1"),
                    ("id", "job1"),
                    ("issue", "2045"),
                    ("repository", "yesvus/ops"),
                    ("at", "codex"),
                    ("am", "claude-opus-5-5"),
                    ("started_at", "2026-11-28T00:00:00Z"),
                    ("wt", worktree),
                    ("tool_dir", tool_dir),
                    ("HOME", home),
                )
            )
            + record_fn
            + "record pr pr https://example.invalid/pr 0123456789abcdef\n",
            encoding="utf-8",
        )
        env = {"PATH": os.environ["PATH"], "MARKER": str(marker)}
        # setup-python may need this to locate libpython for the subprocess.
        if "LD_LIBRARY_PATH" in os.environ:
            env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        result = subprocess.run(
            ["bash", str(driver)],
            cwd=worktree,
            env=env,
            capture_output=True, text=True, timeout=15,
        )
        return result, batch / "outcomes.jsonl", marker

    def test_record_ignores_planted_helpers_in_worktree_cwd(self):
        result, outcomes, marker = self.run_record(self.record_fn)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(marker.exists(), "record imported a helper from the worktree cwd")
        row = json.loads(outcomes.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["tier"], "top")
        self.assertEqual(
            {key: row["usage"][key] for key in ("runner", "status", "sessions")},
            {"runner": "codex", "status": "not_found", "sessions": 0},
        )

    def test_planted_helpers_are_not_a_fallback_without_tool_helpers(self):
        # A batch copy can lack the helpers; the worktree still must not supply
        # them.
        with tempfile.TemporaryDirectory() as empty:
            result, outcomes, marker = self.run_record(self.record_fn, tool_dir=empty)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(marker.exists())
            row = json.loads(outcomes.read_text(encoding="utf-8").splitlines()[-1])
            self.assertIsNone(row["usage"])
            self.assertIsNone(row["tier"])
            report = (outcomes.parent / "job1/report.log").read_text(encoding="utf-8")
            self.assertIn("WARN usage helper failed", report)
            self.assertIn("WARN tiers helper unavailable", report)

            # Negative control: without -I the planted modules are imported.
            result, outcomes, marker = self.run_record(
                self.record_fn.replace("python3 -I", "python3"), tool_dir=empty,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(marker.exists())
            row = json.loads(outcomes.read_text(encoding="utf-8").splitlines()[-1])
            self.assertEqual(row["usage"], {"planted": True})
            self.assertEqual(row["tier"], "planted")

    def test_usage_helper_failure_is_logged_and_recorded_as_null(self):
        with tempfile.TemporaryDirectory() as tools:
            Path(tools, "job_usage.py").write_text(
                "raise RuntimeError('usage unavailable')\n", encoding="utf-8",
            )
            result, outcomes, marker = self.run_record(self.record_fn, tool_dir=tools)
            self.assertEqual(result.returncode, 0, result.stderr)
            row = json.loads(outcomes.read_text(encoding="utf-8").splitlines()[-1])
            self.assertIsNone(row["usage"])
            report = (outcomes.parent / "job1/report.log").read_text(encoding="utf-8")
            self.assertIn("WARN usage helper failed", report)

    def test_missing_tiers_helper_is_logged_and_recorded_as_null(self):
        with tempfile.TemporaryDirectory() as tools:
            helper = SCRIPT.parent / "job_usage.py"
            Path(tools, "job_usage.py").write_text(
                helper.read_text(encoding="utf-8"), encoding="utf-8",
            )
            result, outcomes, marker = self.run_record(self.record_fn, tool_dir=tools)
            self.assertEqual(result.returncode, 0, result.stderr)
            row = json.loads(outcomes.read_text(encoding="utf-8").splitlines()[-1])
            self.assertIsNone(row["tier"])
            self.assertIsNotNone(row["usage"])
            report = (outcomes.parent / "job1/report.log").read_text(encoding="utf-8")
            self.assertIn("WARN tiers helper unavailable", report)
