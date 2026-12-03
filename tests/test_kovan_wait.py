"""Exercise wait_runs against synthetic batch directories."""

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tools.kovan.jobs import Batch
from tools.kovan.routing import Refused

HEAD = "a" * 40
PR = "https://github.com/yesvus/ops/pull/9"


class WaitRunsTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.batch = Batch(self.path, "http://prom.invalid", "/configured/fix", None)
        self.enterContext(patch("tools.kovan.jobs.WAIT_RUNS_POLL_INTERVAL", 0.01))

    def job(self, job_id, status=(), outcome=None, fix_lines=()):
        directory = self.path / job_id
        directory.mkdir()
        lines = [f"2026-11-28T08:00:0{i}Z {job_id} {text}" for i, text in enumerate([*status, *fix_lines])]
        (directory / "status").write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        with (self.path / "events.log").open("a", encoding="utf-8") as log:
            log.writelines(f"{line}\n" for line in lines)
        if outcome:
            with (self.path / "outcomes.jsonl").open("a", encoding="utf-8") as out:
                out.write(json.dumps({"job": job_id, "issue": "2209", "pr": None, "head": None,
                                  "finished_at": "2026-11-28T09:00:00Z", **outcome}) + "\n")
        return directory

    def wait(self, runs, timeout=2):
        return self.batch.wait_runs(runs, timeout)

    def test_done_job(self):
        self.job("j1", ["#2209 start", f"#2209 DONE pr={PR} Review."],
                 {"outcome": "pr", "stage": "pr", "pr": PR, "head": HEAD})
        result = self.wait([{"job_id": "j1"}])
        self.assertEqual(result["runs"], [{"job": "j1", "fix": None, "issue": 2209, "pr": PR,
                                           "head": HEAD, "outcome": "done"}])
        self.assertFalse(result["timed_out"])

    def test_done_job_without_outcome_record_reads_status(self):
        self.job("j1", [f"#2209 DONE pr={PR} Review."])
        run = self.wait([{"job_id": "j1"}])["runs"][0]
        self.assertEqual((run["outcome"], run["pr"], run["head"]), ("done", PR, None))

    def test_fix_round_done(self):
        directory = self.job("j1", [f"#2209 DONE pr={PR} Review."],
                             {"outcome": "pr", "stage": "pr", "pr": PR, "head": "b" * 40},
                             fix_lines=["fix1 start runner=x", f"fix1 pushed commits=1 head={HEAD}"])
        (directory / "fix1.md").write_text("spec", encoding="utf-8")
        run = self.wait([{"job_id": "j1", "fix_name": "fix1"}])["runs"][0]
        self.assertEqual((run["outcome"], run["fix"], run["pr"], run["head"]), ("done", "fix1", PR, HEAD))

    def test_failed_run(self):
        self.job("j1", ["#2209 start", "#2209 FAIL push rc=1"],
                 {"outcome": "failed", "stage": "push"})
        self.assertEqual(self.wait([{"job_id": "j1"}])["runs"][0]["outcome"], "failed")

    def test_failed_fix(self):
        directory = self.job("j1", ["#2209 DONE no-commits"], fix_lines=["fix1 FAIL worker rc=1"])
        (directory / "fix1.md").write_text("spec", encoding="utf-8")
        self.assertEqual(self.wait([{"job_id": "j1", "fix_name": "fix1"}])["runs"][0]["outcome"], "failed")

    def test_no_commit_run_is_never_done(self):
        self.job("j1", ["#2209 DONE no-commits"], {"outcome": "no_change", "stage": "no_commit"})
        self.job("j2", ["#2209 FAIL no_commit rc=1"], {"outcome": "failed", "stage": "no_commit"})
        d3 = self.job("j3", ["#2209 DONE pr=x"], fix_lines=["fix1 no-commit"])
        (d3 / "fix1.md").write_text("spec", encoding="utf-8")
        runs = self.wait([{"job_id": "j1"}, {"job_id": "j2"}, {"job_id": "j3", "fix_name": "fix1"}])["runs"]
        self.assertEqual([run["outcome"] for run in runs], ["no_commit"] * 3)

    def test_running_times_out(self):
        self.job("j1", ["#2209 start author=codex:m"])
        before = (self.path / "events.log").read_bytes()
        result = self.wait([{"job_id": "j1"}], timeout=1)
        self.assertEqual(result["runs"][0]["outcome"], "running")
        self.assertTrue(result["timed_out"])
        self.assertEqual((self.path / "events.log").read_bytes(), before)

    def test_returns_when_any_run_finishes(self):
        self.job("j1", ["#2209 start"])
        self.job("j2", ["#7 DONE no-commits"])
        result = self.wait([{"job_id": "j1"}, {"job_id": "j2"}])
        self.assertEqual([run["outcome"] for run in result["runs"]], ["running", "no_commit"])
        self.assertFalse(result["timed_out"])

    def test_invalid_ids_are_refused(self):
        self.job("j1", ["#2209 start"])
        for runs in ([{"job_id": "../j1"}], [{"job_id": "J1"}], [{"job_id": "nogh"}], [{"job_id": "missing"}],
                     [{"job_id": "j1", "fix_name": "../x"}], [{"job_id": "j1", "fix_name": "nospec"}],
                     [{"job_id": "j1", "extra": 1}], [], "j1"):
            with self.subTest(runs=runs), self.assertRaises(Refused):
                self.wait(runs)

    def test_job_owned_names_are_refused_but_unstarted_fix_is_running(self):
        directory = self.job("j1", ["#2209 DONE no-commits"])
        for name in ("scope", "issue", "author", "review", "pr-body", "summary"):
            (directory / f"{name}.md").write_text("x", encoding="utf-8")
            with self.subTest(name=name), self.assertRaises(Refused):
                self.wait([{"job_id": "j1", "fix_name": name}])
        (directory / "fix2.md").write_text("spec", encoding="utf-8")
        result = self.wait([{"job_id": "j1", "fix_name": "fix2"}], timeout=1)
        self.assertEqual(result["runs"][0]["outcome"], "running")
        self.assertTrue(result["timed_out"])

    def test_stale_outcome_row_of_reused_id_is_ignored(self):
        self.job("j1", ["#2209 start author=codex:m"],
                 {"outcome": "pr", "stage": "pr", "pr": PR, "head": HEAD,
                  "finished_at": "2026-11-28T07:00:00Z"})
        result = self.wait([{"job_id": "j1"}], timeout=1)
        self.assertEqual(result["runs"][0]["outcome"], "running")
        self.assertEqual(result["runs"][0]["head"], None)

    def test_stale_fix_event_of_reused_id_is_ignored(self):
        directory = self.job("j1", ["#2209 start"])
        (directory / "fix1.md").write_text("spec", encoding="utf-8")
        with (self.path / "events.log").open("a", encoding="utf-8") as log:
            log.write(f"2026-11-27T01:00:00Z j1 fix1 pushed commits=1 head={HEAD}\n")
        self.assertEqual(self.wait([{"job_id": "j1", "fix_name": "fix1"}], timeout=1)["runs"][0]["outcome"],
                         "running")

    def test_done_status_waits_for_outcome_row(self):
        directory = self.job("j1", [f"#2209 DONE pr={PR} Review."])
        result = self.wait([{"job_id": "j1"}], timeout=1)
        self.assertTrue(result["timed_out"])
        self.assertEqual((result["runs"][0]["outcome"], result["runs"][0]["head"]), ("done", None))
        self.assertNotIn("pending", result["runs"][0])
        row = {"job": "j1", "issue": "2209", "pr": PR, "head": HEAD, "outcome": "pr", "stage": "pr",
               "finished_at": "2026-11-28T09:00:00Z"}
        with patch("tools.kovan.jobs.sleep",
                   side_effect=lambda _: (self.path / "outcomes.jsonl").write_text(json.dumps(row) + "\n")):
            result = self.wait([{"job_id": "j1"}], timeout=5)
        self.assertFalse(result["timed_out"])
        self.assertEqual((result["runs"][0]["outcome"], result["runs"][0]["head"]), ("done", HEAD))
        self.assertTrue(directory.is_dir())

    def test_fix_refuses_job_owned_names_without_writing(self):
        window = datetime(2026, 11, 28, 12, tzinfo=UTC)
        batch = Batch(self.path, "http://prom.invalid", "/configured/fix", window - timedelta(minutes=1))
        directory = self.job("j1", ["#2209 DONE no-commits"], {"outcome": "no_change", "stage": "no_commit"})
        (directory / "wt").mkdir()
        (directory / "wt" / ".git").write_text("gitdir: /fixture\n", encoding="utf-8")
        clock = self.enterContext(patch("tools.kovan.jobs.datetime", wraps=datetime))
        clock.now.return_value = window
        launched = self.enterContext(patch("tools.kovan.jobs.launch", return_value=1))
        before = sorted(entry.name for entry in directory.iterdir())
        for name in ("summary", "pr-body"):
            with self.subTest(name=name), self.assertRaisesRegex(Refused, "job-owned"):
                batch.fix("j1", name, "Change")
        self.assertEqual(sorted(entry.name for entry in directory.iterdir()), before)
        launched.assert_not_called()

    def test_pending_run_is_running_when_another_run_settles(self):
        self.job("j1", [f"#1 DONE pr={PR} Review."])
        self.job("j2", ["#2 DONE no-commits"])
        result = self.wait([{"job_id": "j1"}, {"job_id": "j2"}])
        self.assertFalse(result["timed_out"])
        self.assertEqual([(run["outcome"], run["head"]) for run in result["runs"]],
                         [("running", None), ("no_commit", None)])

    def test_failed_outcome_record_settles_done_without_waiting(self):
        self.job("j1", [f"#2209 DONE pr={PR} Review.", "#2209 WARN outcome record failed"])
        slept = []
        with patch("tools.kovan.jobs.sleep", side_effect=slept.append):
            result = self.wait([{"job_id": "j1"}], timeout=60)
        self.assertEqual(slept, [])
        self.assertFalse(result["timed_out"])
        run = result["runs"][0]
        self.assertEqual((run["outcome"], run["pr"], run["head"]), ("done", PR, None))

    def test_done_without_warning_stays_pending_until_timeout(self):
        self.job("j1", [f"#2209 DONE pr={PR} Review."])
        slept = []
        with patch("tools.kovan.jobs.sleep", side_effect=slept.append):
            result = self.batch.wait_runs([{"job_id": "j1"}], 1)
        self.assertTrue(slept)
        self.assertTrue(result["timed_out"])

    def test_invalid_timeout_is_refused(self):
        self.job("j1", ["#2209 start"])
        for timeout in (0, -1, 1801, True, "5", None):
            with self.subTest(timeout=timeout), self.assertRaises(Refused):
                self.batch.wait_runs([{"job_id": "j1"}], timeout)


if __name__ == "__main__":
    unittest.main()
