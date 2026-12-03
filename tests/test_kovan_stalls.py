"""Exercise stall detection with synthetic runner activity and a fixed clock."""

import errno
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from tools.kovan.jobs import Batch
from tools.kovan.routing import Refused

NS = 1_000_000_000
NOW = 1_800_000_000
START = "2026-11-28T08:00:00Z"


class StallTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.batch = self.new_batch()
        self.log = self.root / "events.log"
        self.clock = self.enterContext(patch("tools.kovan.jobs.time_ns", return_value=NOW * NS))
        self.enterContext(patch.dict(os.environ, {"KOVAN_STALL_SECONDS": "900"}))

    def new_batch(self):
        return Batch(self.root, "http://prom.invalid", "/configured/fix", None)

    def event(self, job, text):
        line = f"{START} {job} {text}\n"
        with self.log.open("a", encoding="utf-8") as log:
            log.write(line)
        return line

    def age(self, path, seconds):
        mtime = (NOW - seconds) * NS
        os.utime(path, ns=(mtime, mtime))

    def file(self, path, age, content="output"):
        path.write_text(content, encoding="utf-8")
        self.age(path, age)
        return path

    def job(self, name="j1", text="#2183 start", age=900):
        path = self.root / name
        path.mkdir()
        self.file(path / "status", age, self.event(name, text))
        return path

    def wait(self, **kwargs):
        return self.batch.wait_runs([{"job_id": "j1"}], **kwargs)

    def test_events_and_wait_report_stall_without_sleeping_or_updating_status(self):
        status = self.job() / "status"
        before = (status.read_bytes(), status.stat().st_mtime_ns)
        with patch("tools.kovan.jobs.sleep") as sleep:
            events = self.batch.events(since=1, wait_seconds=30)
            result = self.wait()
            sleep.assert_not_called()
        self.assertEqual(events["cursor"], 2)
        self.assertEqual([(event["job"], event["kind"]) for event in events["events"]], [("j1", "stalled")])
        self.assertIn("stalled job idle_seconds=900", events["events"][0]["text"])
        self.assertFalse(result["timed_out"])
        run = result["runs"][0]
        self.assertEqual((run["outcome"], run["idle_seconds"], run["pending"]), ("stalled", 900, False))
        self.assertEqual((status.read_bytes(), status.stat().st_mtime_ns), before)
        self.assertEqual(len(self.log.read_text().splitlines()), 2)

    def test_restart_deduplicates_until_new_output_ages(self):
        path = self.job()
        first = self.batch.events(since=1)
        restarted = self.new_batch()
        self.assertEqual(restarted.events(since=first["cursor"])["events"], [])
        self.file(path / "author.out", 0)
        self.assertEqual(restarted.events(since=first["cursor"])["events"], [])
        self.clock.return_value += 900 * NS
        second = restarted.events(since=first["cursor"])
        self.assertEqual([event["kind"] for event in second["events"]], ["stalled"])

    def test_recent_output_keeps_job_running(self):
        self.file(self.job() / "log.txt", 899)
        self.assertEqual(self.batch.events(since=1)["events"], [])

    def test_finished_jobs_do_not_stall(self):
        self.job("done", "#2183 DONE pr=https://example.invalid/pull/1")
        self.job("no-commit", "#2183 DONE no-commits")
        self.job("failed", "#2183 FAIL worker rc=1")
        self.assertEqual(self.batch.events(since=3)["events"], [])

    def test_fix_only_counts_its_own_activity(self):
        path = self.job(text="#2183 DONE no-commits", age=0)
        self.file(path / "log.txt", 0)
        self.file(path / "fix-a.md", 0)
        self.file(path / "fix-b.md", 0)
        self.file(path / "fix-a.out", 950)
        self.file(path / "fix-b.out", 0)
        self.event("j1", "fix-a start runner=codex")
        self.event("j1", "fix-b start runner=codex")
        result = self.batch.wait_runs([{"job_id": "j1", "fix_name": name} for name in ("fix-a", "fix-b")])
        self.assertEqual([run["outcome"] for run in result["runs"]], ["stalled", "running"])
        self.assertEqual(result["runs"][0]["idle_seconds"], 950)
        events = self.batch.events(since=3)["events"]
        self.assertEqual(len(events), 1)
        self.assertIn("stalled fix=fix-a idle_seconds=950", events[0]["text"])

    def test_old_fix_status_does_not_make_reused_round_stall(self):
        path = self.job(text="#2183 DONE no-commits")
        self.file(path / "fix-a.md", 0)
        with self.log.open("a", encoding="utf-8") as log:
            log.write("2026-11-27T08:00:00Z j1 fix-a start runner=codex\n")
        self.assertEqual(self.batch.events(since=2)["events"], [])

    def test_concurrent_observers_write_one_event(self):
        self.job()
        ready = Barrier(2)

        def observe():
            batch = self.new_batch()
            ready.wait(timeout=5)
            return batch.events(since=1)["events"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(observe) for _ in range(2)]
            self.assertEqual([[event["seq"] for event in call.result()] for call in calls], [[2], [2]])
        self.assertEqual(len(self.log.read_text().splitlines()), 2)

    def test_stall_seconds_bounds_and_override(self):
        self.job(age=65)
        with patch.dict(os.environ, {"KOVAN_STALL_SECONDS": "86400"}):
            for invalid in (59, 86401, True, "60"):
                with self.subTest(invalid=invalid), self.assertRaisesRegex(Refused, "stall_seconds"):
                    self.wait(stall_seconds=invalid)
            self.assertEqual(self.batch.events(since=1)["events"], [])
            self.assertEqual(self.wait(stall_seconds=60)["runs"][0]["outcome"], "stalled")
        with patch.dict(os.environ, {"KOVAN_STALL_SECONDS": "65"}):
            self.assertEqual(self.wait()["runs"][0]["idle_seconds"], 65)
            self.assertEqual(self.batch.events(since=1)["events"][0]["kind"], "stalled")
        with patch.dict(os.environ, {"KOVAN_STALL_SECONDS": "invalid"}):
            with self.assertRaisesRegex(Refused, "stall_seconds"):
                self.batch.events()

    def test_long_poll_detects_stall_as_threshold_elapses(self):
        self.job(age=899)

        def tick(_):
            self.clock.return_value += NS

        with patch("tools.kovan.jobs.sleep", side_effect=tick) as sleep:
            events = self.batch.events(since=1, wait_seconds=30)["events"]
        sleep.assert_called_once()
        self.assertEqual([event["kind"] for event in events], ["stalled"])

    def test_partial_event_is_preserved_until_complete(self):
        self.job()
        with self.log.open("a", encoding="utf-8") as log:
            log.write(f"{START} j1 #2183 author")
        self.assertEqual(self.batch.events(since=1)["events"], [])
        with self.log.open("a", encoding="utf-8") as log:
            log.write(" rc=0\n")
        events = self.batch.events(since=1)["events"]
        self.assertEqual([event["kind"] for event in events], ["author_exit", "stalled"])

    def test_activity_symlink_is_refused(self):
        path = self.job()
        (path / "author.out").symlink_to(path / "status")
        with self.assertRaises(OSError):
            self.batch.events(since=1)
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def test_queued_fix_does_not_stall_before_start(self):
        path = self.job(text="#2183 DONE no-commits", age=0)
        self.file(path / "fix-a.md", 900)
        self.event("j1", "fix-a queued")
        self.assertEqual(self.batch.events(since=2)["events"], [])
        with patch("tools.kovan.jobs.sleep"), patch(
                "tools.kovan.jobs.monotonic", side_effect=[100.0, 100.5, 102.0]):
            queued = self.batch.wait_runs(
                [{"job_id": "j1", "fix_name": "fix-a"}], timeout_seconds=1,
            )
        self.assertEqual(queued["runs"][0]["outcome"], "running")
        started = datetime.fromtimestamp(NOW - 900, UTC).isoformat()
        with self.log.open("a", encoding="utf-8") as log:
            log.write(f"{started} j1 fix-a start runner=codex\n")
        result = self.batch.wait_runs([{"job_id": "j1", "fix_name": "fix-a"}])
        self.assertEqual(result["runs"][0]["outcome"], "stalled")
        self.assertEqual(result["runs"][0]["idle_seconds"], 900)
        events = self.batch.events(since=3)["events"]
        self.assertEqual([event["kind"] for event in events], ["stalled"])
        self.assertEqual(self.batch.events(since=4)["events"], [])

    def test_one_unreadable_target_does_not_abort_event_stream(self):
        bad = self.job("bad")
        (bad / "log.txt").symlink_to(bad / "status")
        self.job("j2")
        events = self.batch.events(since=0)["events"]
        stalled = [event for event in events if event["kind"] == "stalled"]
        self.assertEqual([(event["job"], event["kind"]) for event in stalled], [("j2", "stalled")])
        self.assertEqual(len(self.log.read_text().splitlines()), 3)

    def test_unlistable_job_directory_does_not_abort_event_stream(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory modes")
        locked = self.job("locked")
        self.job("j2")
        mode = locked.stat().st_mode
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, mode)
        events = self.batch.events(since=0)["events"]
        stalled = [event for event in events if event["kind"] == "stalled"]
        self.assertEqual([(event["job"], event["kind"]) for event in stalled], [("j2", "stalled")])

    def test_partial_tail_defers_event_but_reports_stall(self):
        self.job()
        with self.log.open("a", encoding="utf-8") as log:
            log.write(f"{START} j1 #2183 author")
        before = self.log.read_bytes()
        with patch("tools.kovan.jobs.sleep") as sleep:
            result = self.wait()
            sleep.assert_not_called()
        self.assertEqual(result["runs"][0]["outcome"], "stalled")
        self.assertEqual(self.log.read_bytes(), before)
        with self.log.open("a", encoding="utf-8") as log:
            log.write(" rc=0\n")
        events = self.batch.events(since=1)["events"]
        self.assertEqual([event["kind"] for event in events], ["author_exit", "stalled"])
        self.assertEqual(self.batch.events(since=3)["events"], [])

    def test_failed_stall_append_still_reports_stall_and_retries(self):
        self.job()
        with patch.object(Batch, "append_event",
                          side_effect=OSError(errno.ENOSPC, "no space left")):
            result = self.wait()
        self.assertFalse(result["timed_out"])
        run = result["runs"][0]
        self.assertEqual((run["outcome"], run["idle_seconds"]), ("stalled", 900))
        self.assertEqual(len(self.log.read_text().splitlines()), 1)
        events = self.batch.events(since=1)["events"]
        self.assertEqual([event["kind"] for event in events], ["stalled"])
        self.assertEqual(len(self.log.read_text().splitlines()), 2)
        self.assertEqual(self.batch.events(since=2)["events"], [])

    def test_failed_stall_append_keeps_scanning_other_targets(self):
        self.job("bad")
        self.job("j2")
        append = Batch.append_event

        def flaky(batch, subject, message, *, status=None):
            if subject == "bad":
                raise OSError(errno.ENOSPC, "no space left")
            return append(batch, subject, message, status=status)

        with patch.object(Batch, "append_event", flaky):
            events = self.batch.events(since=0)["events"]
        self.assertEqual(
            [(event["job"], event["kind"]) for event in events],
            [("bad", "start"), ("j2", "start"), ("j2", "stalled")],
        )
        self.assertEqual(len(self.log.read_text().splitlines()), 3)
        retried = self.batch.events(since=3)["events"]
        self.assertEqual([(event["job"], event["kind"]) for event in retried], [("bad", "stalled")])

    def test_job_spec_file_is_baseline_until_activity_exists(self):
        path = self.root / "j1"
        path.mkdir()
        self.file(path / "scope.md", 900)
        events = self.batch.events(since=0)["events"]
        self.assertEqual([event["kind"] for event in events], ["stalled"])
        self.assertIn("stalled job idle_seconds=900", events[0]["text"])
        self.assertIn(f"activity_ns={(NOW - 900) * NS}", events[0]["text"])
        self.assertEqual(self.batch.events(since=1)["events"], [])

    def test_fix_spec_file_is_baseline_until_activity_exists(self):
        path = self.root / "j1"
        path.mkdir()
        self.file(path / "fix-a.md", 900)
        events = self.batch.events(since=0)["events"]
        self.assertEqual([event["kind"] for event in events], ["stalled"])
        self.assertIn("stalled fix=fix-a idle_seconds=900", events[0]["text"])
        self.assertIn(f"activity_ns={(NOW - 900) * NS}", events[0]["text"])

    def test_malformed_outcome_row_does_not_abort_event_stream(self):
        self.job()
        (self.root / "outcomes.jsonl").write_text("{bad\n", encoding="utf-8")
        events = self.batch.events(since=0)["events"]
        stalled = [event for event in events if event["kind"] == "stalled"]
        self.assertEqual(len(stalled), 1)
        self.assertEqual(stalled[0]["job"], "j1")
        self.assertIn("stalled job idle_seconds=900", stalled[0]["text"])

    def test_invalid_job_id_outcome_row_does_not_abort_event_stream(self):
        self.job()
        (self.root / "outcomes.jsonl").write_text('{"job": "J1"}\n', encoding="utf-8")
        events = self.batch.events(since=0)["events"]
        stalled = [event for event in events if event["kind"] == "stalled"]
        self.assertEqual(len(stalled), 1)
        self.assertEqual(stalled[0]["job"], "j1")
        self.assertIn("stalled job idle_seconds=900", stalled[0]["text"])
        self.assertEqual(self.wait()["runs"][0]["outcome"], "stalled")

    def test_invalid_job_id_outcome_row_still_refused_in_strict_mode(self):
        self.job()
        (self.root / "outcomes.jsonl").write_text('{"job": "J1"}\n', encoding="utf-8")
        with self.assertRaises(Refused):
            self.batch.status("j1")

    def test_stale_fix_spec_from_earlier_attempt_does_not_stall(self):
        path = self.root / "j1"
        path.mkdir()
        attempt = datetime.fromtimestamp(NOW - 100, UTC).isoformat()
        (path / "status").write_text(f"{attempt} j1 #2183 DONE no-commits\n", encoding="utf-8")
        self.age(path / "status", 0)
        self.file(path / "fix-old.md", 900)
        started = datetime.fromtimestamp(NOW - 50, UTC).isoformat()
        with self.log.open("a", encoding="utf-8") as log:
            log.write(f"{started} j1 fix-new start runner=codex\n")
        self.file(path / "fix-new.md", 900)
        self.clock.return_value += 900 * NS
        events = self.batch.events(since=0)["events"]
        stalled = [event["text"] for event in events if event["kind"] == "stalled"]
        self.assertEqual([text.split()[1] for text in stalled], ["fix=fix-new"])
        self.assertNotIn("fix-old", self.log.read_text())

    def test_current_fix_routing_event_makes_spec_a_stall_target(self):
        path = self.job(age=0)
        self.file(path / "fix-a.md", 900)
        self.event("j1", 'fix-a {"action": "fix", "override": false}')
        first = self.batch.events(since=1)
        stalled = [event for event in first["events"] if event["kind"] == "stalled"]
        self.assertEqual([event["kind"] for event in stalled], ["stalled"])
        self.assertEqual(stalled[0]["job"], "j1")
        self.assertIn("stalled fix=fix-a idle_seconds=900", stalled[0]["text"])
        self.assertEqual(self.batch.events(since=first["cursor"])["events"], [])

    def test_routing_event_before_current_attempt_does_not_stall(self):
        path = self.job(age=0)
        self.file(path / "fix-a.md", 900)
        with self.log.open("a", encoding="utf-8") as log:
            log.write('2026-11-27T08:00:00Z j1 fix-a {"action": "fix"}\n')
        self.assertEqual(self.batch.events(since=2)["events"], [])
        self.assertEqual(len(self.log.read_text().splitlines()), 2)

    def test_non_fix_routing_text_does_not_make_spec_a_target(self):
        path = self.job(age=0)
        self.file(path / "fix-a.md", 900)
        self.event("j1", 'fix-a {"action": "dispatch"}')
        self.event("j1", "fix-a not-json")
        self.assertEqual(self.batch.events(since=3)["events"], [])
        self.assertEqual(len(self.log.read_text().splitlines()), 3)
