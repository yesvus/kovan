"""Record Claude Code subagent jobs in Kovan batch outcomes."""

import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools/kovan/record_subagent.py"
STATS = ROOT / "tools/kovan/stats.py"
METRICS = ROOT / "tools/kovan/metrics.py"
STARTED = "2026-11-30T09:00:00+03:00"
FINISHED = "2026-11-30T09:07:30+03:00"
# Holds the outcomes lock the way accounting.sh does, then waits for the test
# to let it go so the holder never releases on a timer of its own.
LOCK_HOLDER = """
import fcntl
import os
import sys
import time
from pathlib import Path

lock, ready, release = (Path(argument) for argument in sys.argv[1:4])
fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
fcntl.flock(fd, fcntl.LOCK_EX)
ready.write_text("held", encoding="utf-8")
deadline = time.monotonic() + 10
while not release.exists():
    if time.monotonic() > deadline:
        sys.exit(1)
    time.sleep(0.002)
fcntl.flock(fd, fcntl.LOCK_UN)
os.close(fd)
"""


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


record_subagent = load_module("kovan_record_subagent", TOOL)
metrics = load_module("kovan_record_subagent_metrics", METRICS)


def record(*options, batch):
    return subprocess.run(
        [TOOL, batch, "--model", "sonnet", "--issue", "2397",
         "--started", STARTED, "--finished", FINISHED, *options],
        capture_output=True, text=True,
    )


def lines(batch):
    return (Path(batch) / "outcomes.jsonl").read_text(encoding="utf-8").splitlines()


class KovanRecordSubagentTests(unittest.TestCase):
    def test_one_run_appends_one_row(self):
        with tempfile.TemporaryDirectory() as batch:
            done = record("--outcome", "pr", "--pr", "https://example.invalid/pull/1", batch=batch)
            self.assertEqual(done.returncode, 0, done.stderr)
            line, = lines(batch)
        row = json.loads(line)
        self.assertRegex(row.pop("job"), r"^claude-2397-20261130T060000Z-[0-9a-f]{6}$")
        self.assertEqual(row, {
            "issue": "2397",
            "repo": "yesvus/ops",
            "runner": "claude",
            "model": "sonnet",
            "outcome": "pr",
            "stage": "author",
            "started_at": "2026-11-30T06:00:00Z",
            "finished_at": "2026-11-30T06:07:30Z",
            "wall_seconds": 450,
            "pr": "https://example.invalid/pull/1",
            "exit_code": 0,
            "tier": "mid",
            "tokens_in": None,
            "tokens_out": None,
            "tokens_reason": "not_reported",
        })

    def test_two_runs_append_two_rows(self):
        with tempfile.TemporaryDirectory() as batch:
            for job in ("first", "second"):
                done = record("--outcome", "pr", "--job", job, batch=batch)
                self.assertEqual(done.returncode, 0, done.stderr)
            rows = [json.loads(line) for line in lines(batch)]
        self.assertEqual([row["job"] for row in rows], ["first", "second"])
        self.assertEqual({row["pr"] for row in rows}, {None})

    def test_generated_job_ids_are_unique(self):
        with tempfile.TemporaryDirectory() as batch:
            for _ in range(2):
                done = record("--outcome", "pr", batch=batch)
                self.assertEqual(done.returncode, 0, done.stderr)
            jobs = [json.loads(line)["job"] for line in lines(batch)]
        self.assertEqual(len(set(jobs)), 2)

    def test_custom_repo_is_recorded(self):
        with tempfile.TemporaryDirectory() as batch:
            done = record("--outcome", "pr", "--repo", "yesvus-labs/example", batch=batch)
            self.assertEqual(done.returncode, 0, done.stderr)
            row = json.loads(lines(batch)[0])
        self.assertEqual(row["repo"], "yesvus-labs/example")

    def test_exit_code_matches_outcome(self):
        with tempfile.TemporaryDirectory() as batch:
            for outcome, code in (
                ("pr", 0), ("no_change", 0), ("failed", 1), ("interrupted", 130),
            ):
                done = record("--outcome", outcome, batch=batch)
                self.assertEqual(done.returncode, 0, done.stderr)
            exit_codes = [json.loads(line)["exit_code"] for line in lines(batch)]
        self.assertEqual(exit_codes, [0, 0, 1, 130])

    def test_row_is_accepted_by_metrics_reader(self):
        with tempfile.TemporaryDirectory() as root:
            batch = Path(root) / "day-20261130"
            batch.mkdir()
            done = record("--outcome", "pr", batch=batch)
            self.assertEqual(done.returncode, 0, done.stderr)
            output = metrics.render(root)
        self.assertIn("kovan_metrics_read_errors 0\n", output)
        self.assertIn(
            'kovan_job_outcomes{runner="claude",model="sonnet",outcome="pr",stage="author"} 1\n',
            output,
        )

    def test_append_retries_short_writes(self):
        with tempfile.TemporaryDirectory() as batch:
            directory = Path(batch)
            row = {"job": "short", "payload": "x" * 100}
            real_write = os.write
            calls = []

            def write_one_byte(fd, data):
                calls.append(len(data))
                return real_write(fd, bytes(data[:1]))

            with mock.patch.object(record_subagent.os, "write", side_effect=write_one_byte):
                record_subagent.append(directory, row)
            written = lines(batch)
        self.assertGreater(len(calls), 1)
        self.assertEqual(len(written), 1)
        self.assertEqual(json.loads(written[0]), row)

    def test_append_waits_for_the_outcomes_lock(self):
        with tempfile.TemporaryDirectory() as batch:
            directory = Path(batch)
            ready = directory / "holder-ready"
            release = directory / "holder-release"
            holder = subprocess.Popen(
                [sys.executable, "-c", LOCK_HOLDER,
                 str(directory / ".outcomes.lock"), str(ready), str(release)],
            )
            try:
                deadline = time.monotonic() + 5
                while not ready.exists():
                    self.assertLess(time.monotonic(), deadline, "lock holder never started")
                    time.sleep(0.002)
                writer = threading.Thread(
                    target=record_subagent.append, args=(directory, {"job": "locked"}),
                )
                writer.start()
                try:
                    # An unlocked append writes straight away; a locked one is
                    # still blocked while the holder keeps the lock.
                    until = time.monotonic() + 0.5
                    while time.monotonic() < until:
                        self.assertFalse(
                            (directory / "outcomes.jsonl").exists(),
                            "append wrote without the outcomes lock",
                        )
                        self.assertTrue(writer.is_alive())
                        time.sleep(0.005)
                finally:
                    release.write_text("go", encoding="utf-8")
                    writer.join(timeout=5)
                self.assertFalse(writer.is_alive())
                self.assertEqual(holder.wait(timeout=5), 0)
            finally:
                holder.kill()
                holder.wait()
            self.assertEqual([json.loads(line) for line in lines(batch)], [{"job": "locked"}])

    def test_write_error_exits_non_zero(self):
        with tempfile.TemporaryDirectory() as batch:
            with mock.patch.object(
                record_subagent.os, "write", side_effect=OSError("disk full")
            ), mock.patch("sys.stderr", new=io.StringIO()):
                with self.assertRaises(SystemExit) as caught:
                    record_subagent.main([
                        batch, "--model", "sonnet", "--issue", "2397",
                        "--started", STARTED, "--finished", FINISHED, "--outcome", "pr",
                    ])
        self.assertNotEqual(caught.exception.code, 0)

    def test_stats_counts_the_claude_row(self):
        with tempfile.TemporaryDirectory() as batch:
            self.assertEqual(record("--outcome", "pr", batch=batch).returncode, 0)
            data = json.loads(subprocess.run(
                [STATS, batch, "--window", "2026-11-30", "--json"],
                check=True, capture_output=True, text=True,
            ).stdout)
        day = data["shifts"]["day"]
        self.assertEqual(day["jobs_started"], 1)
        self.assertEqual(day["jobs_by_runner_model"], [{
            "runner": "claude", "model": "sonnet", "jobs_started": 1,
            "outcomes": {"pr": 1},
        }])
        self.assertEqual(day["job_wall_time_seconds"], {"median": 450, "p90": 450})

    def test_negative_duration_is_refused(self):
        with tempfile.TemporaryDirectory() as batch:
            done = subprocess.run(
                [TOOL, batch, "--model", "sonnet", "--issue", "2397",
                 "--started", FINISHED, "--finished", STARTED, "--outcome", "pr"],
                capture_output=True, text=True,
            )
            self.assertEqual(done.returncode, 2)
            self.assertIn("before", done.stderr)
            self.assertFalse((Path(batch) / "outcomes.jsonl").exists())

    def test_append_after_partial_row_starts_on_fresh_line(self):
        with tempfile.TemporaryDirectory() as root:
            batch = Path(root) / "day-20261130"
            batch.mkdir()
            first = record("--outcome", "pr", "--job", "first", batch=batch)
            self.assertEqual(first.returncode, 0, first.stderr)
            fragment = '{"job":"x","sta'
            with open(batch / "outcomes.jsonl", "ab") as handle:
                handle.write(fragment.encode("utf-8"))
            second = record("--outcome", "pr", "--job", "second", batch=batch)
            self.assertEqual(second.returncode, 0, second.stderr)

            raw_lines = lines(batch)
            self.assertEqual(len(raw_lines), 3)
            self.assertEqual(json.loads(raw_lines[0])["job"], "first")
            self.assertEqual(raw_lines[1], fragment)
            self.assertEqual(json.loads(raw_lines[2])["job"], "second")

            metrics_output = metrics.render(root)
            self.assertIn("kovan_metrics_read_errors 1\n", metrics_output)
            self.assertIn(
                'kovan_job_outcomes{runner="claude",model="sonnet",outcome="pr",stage="author"} 2\n',
                metrics_output,
            )

            stats_data = json.loads(subprocess.run(
                [STATS, batch, "--window", "2026-11-30", "--json"],
                check=True, capture_output=True, text=True,
            ).stdout)
            self.assertEqual(stats_data["shifts"]["day"]["jobs_started"], 2)
            self.assertEqual(stats_data["shifts"]["window"]["unparsed_lines"], 1)
            self.assertEqual(stats_data["undated_unparsed_lines"], 1)

    def test_unknown_outcome_is_refused(self):
        with tempfile.TemporaryDirectory() as batch:
            done = record("--outcome", "done", batch=batch)
            self.assertEqual(done.returncode, 2)
            self.assertIn("--outcome", done.stderr)
            self.assertFalse((Path(batch) / "outcomes.jsonl").exists())


if __name__ == "__main__":
    unittest.main()
