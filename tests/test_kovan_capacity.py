"""Test Kovan admission against offline batch files."""

import errno
import fcntl
import importlib
import os
import sys
import tempfile
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tools.kovan import capacity, gates, jobs
from tools.kovan.jobs import Batch
from tools.kovan.routing import Refused


class CapacityTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.now = datetime(2026, 11, 28, 12, tzinfo=UTC)
        for module in ("jobs", "capacity"):
            clock = self.enterContext(patch(f"tools.kovan.{module}.datetime", wraps=datetime))
            clock.now.return_value = self.now
        self.enterContext(patch.dict(os.environ, {
            "KOVAN_MAX_RUNNING": "8",
            "KOVAN_MAX_NEW_PER_WAKE": "10",
            "KOVAN_WAKE_SECONDS": "900",
        }))
        self.batch = Batch(self.path, "http://prom.invalid", "/configured/fix",
                           self.now - timedelta(minutes=1))
        self.select = self.enterContext(patch.object(
            Batch, "select_executor", return_value={"runner": "codex", "model": "fixture"},
        ))
        self.gates = self.enterContext(patch(
            "tools.kovan.jobs.gates.check_dispatch_gates",
            return_value=gates.WaitingHumanStatus(count=None, limit=15, notify=False),
        ))
        self.launch = self.enterContext(patch("tools.kovan.jobs.launch", return_value=123))

    def dispatch(self, name="new"):
        return self.batch.dispatch(2059, "exact-spec", "Change", name)

    def job(self, name, status="setup"):
        path = self.path / name
        (path / "wt").mkdir(parents=True)
        (path / "wt/.git").write_text("gitdir: /fixture\n")
        (path / "status").write_text(f"{self.now.isoformat()} {name} #2059 {status}\n")
        return path

    def orphan(self, name):
        # _start_job creates the directory and scope before the helper launches.
        path = self.path / name
        path.mkdir()
        (path / "scope.md").write_text("Change")
        return path

    def event(self, text, age=0):
        stamp = self.now - timedelta(seconds=age)
        with (self.path / "events.log").open("a") as log:
            log.write(f"{stamp.isoformat()} {text}\n")

    def fill_slots(self, count):
        for i in range(count):
            self.job(f"job-{i}")

    def test_dispatch_refuses_at_eight_and_launches_at_seven(self):
        self.fill_slots(8)
        with self.assertRaisesRegex(Refused, r"KOVAN_MAX_RUNNING=8.*8 running"):
            self.dispatch()
        self.launch.assert_not_called()
        self.assertFalse((self.path / "new").exists())
        self.assertFalse((self.path / "events.log").exists())
        self.job_status_done("job-0")
        self.assertEqual(self.dispatch()["pid"], 123)
        self.launch.assert_called_once()

    def job_status_done(self, name):
        (self.path / name / "status").write_text(
            f"{self.now.isoformat()} {name} #2059 DONE no-commits\n"
        )

    def test_fix_refuses_at_eight_and_launches_at_seven(self):
        self.fill_slots(8)
        job = self.job("finished", "DONE no-commits")
        with self.assertRaisesRegex(Refused, r"KOVAN_MAX_RUNNING=8.*8 running"):
            self.batch.fix("finished", "next", "Change")
        self.launch.assert_not_called()
        self.assertFalse((job / "next.md").exists())
        self.assertFalse((job / ".fix.lock").exists())
        self.assertFalse((self.path / "events.log").exists())
        self.job_status_done("job-0")
        self.assertEqual(self.batch.fix("finished", "next", "Change")["pid"], 123)
        self.launch.assert_called_once()

    def test_fix_round_uses_and_releases_a_slot(self):
        self.fill_slots(7)
        job = self.job("finished", "DONE no-commits")
        (job / "first.md").write_text("Change")
        self.event("finished first start runner=codex")
        with self.assertRaisesRegex(Refused, r"KOVAN_MAX_RUNNING=8.*8 running"):
            self.dispatch()
        self.launch.assert_not_called()
        self.event("finished first no-commit")
        self.dispatch()
        self.launch.assert_called_once()

    def test_rolling_window_counts_job_and_fix_starts(self):
        self.job("finished", "DONE no-commits")
        for i in range(9):
            self.event(f"job-{i} #2059 start", age=20)
        self.event("old #2059 start", age=901)
        self.event("old fix-old start", age=900)
        self.dispatch()
        # An admitted launch consumes headroom before it logs its actual start.
        with self.assertRaisesRegex(Refused, r"10 reached.*9 starts.*1 awaiting"):
            self.batch.fix("finished", "next", "Change")
        self.launch.assert_called_once()
        self.event("new #2059 start")
        with self.assertRaisesRegex(Refused, r"10 reached.*10 starts.*0 awaiting"):
            self.dispatch("another")
        self.launch.assert_called_once()
        self.assertFalse((self.path / "another").exists())
        with patch.dict(os.environ, {"KOVAN_MAX_NEW_PER_WAKE": "11"}):
            self.event("finished fix-new start")
            with self.assertRaisesRegex(Refused, r"11 reached.*11 starts"):
                self.dispatch("another")

    def test_failed_launch_releases_window_reservation(self):
        with patch.dict(os.environ, {"KOVAN_MAX_NEW_PER_WAKE": "1"}):
            self.launch.side_effect = OSError
            with self.assertRaisesRegex(Refused, "failed to launch"):
                self.dispatch()
            self.launch.side_effect = None
            self.assertEqual(self.dispatch("retry")["pid"], 123)

    def test_routing_line_without_start_reserves_window_slot(self):
        with patch.dict(os.environ, {"KOVAN_MAX_NEW_PER_WAKE": "1"}):
            self.event('pending #2059 {"action": "dispatch", "issue": 2059}', age=10)
            with self.assertRaisesRegex(Refused, r"1 reached.*0 starts.*1 awaiting"):
                self.dispatch()
            self.launch.assert_not_called()
            self.assertFalse((self.path / "new").exists())

    def test_expired_routing_line_releases_window_slot(self):
        with patch.dict(os.environ, {"KOVAN_MAX_NEW_PER_WAKE": "1"}):
            self.event('orphan #2059 {"action": "dispatch", "issue": 2059}', age=901)
            self.assertEqual(self.dispatch()["pid"], 123)
            self.launch.assert_called_once()

    def test_orphaned_job_outside_window_does_not_hold_a_slot(self):
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}):
            self.orphan("orphan")
            self.event('orphan #2059 {"action": "dispatch", "issue": 2059}', age=901)
            self.assertEqual(self.dispatch()["pid"], 123)
            self.launch.assert_called_once()

    def test_pending_job_inside_window_holds_a_slot(self):
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}):
            self.orphan("orphan")
            self.event('orphan #2059 {"action": "dispatch", "issue": 2059}', age=10)
            with self.assertRaisesRegex(Refused, r"KOVAN_MAX_RUNNING=1.*1 running"):
                self.dispatch()
            self.launch.assert_not_called()
            self.assertFalse((self.path / "new").exists())

    def test_started_job_holds_a_slot_past_the_window(self):
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}):
            self.orphan("started")
            self.event("started #2059 start runner=codex", age=901)
            with self.assertRaisesRegex(Refused, r"KOVAN_MAX_RUNNING=1.*1 running"):
                self.dispatch()
            self.launch.assert_not_called()

    def test_orphaned_fix_outside_window_does_not_hold_a_slot(self):
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}):
            job = self.orphan("job")
            (job / "next.md").write_text("Change")
            self.event('job next {"action": "fix", "override": false}', age=901)
            self.assertEqual(self.dispatch()["pid"], 123)
            self.launch.assert_called_once()

    def queued_fix(self, name):
        job = self.job(name, "DONE no-commits")
        attempt = self.now - timedelta(seconds=1000)
        queued = self.now - timedelta(seconds=940)
        (job / "next.md").write_text("Change")
        (job / "status").write_text(
            f"{attempt.isoformat()} {name} #2059 DONE no-commits\n"
            f"{queued.isoformat()} {name} next queued\n"
        )
        self.event(f'{name} next {{"action": "fix", "override": false}}', age=950)
        self.event(f"{name} next queued", age=940)
        return job

    def test_queued_fix_with_held_lock_holds_slot_past_window(self):
        job = self.queued_fix("finished")
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}):
            with (job / ".fix.lock").open("w") as holder:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaisesRegex(Refused, r"KOVAN_MAX_RUNNING=1.*1 running"):
                    self.dispatch()
                self.launch.assert_not_called()

    def test_queued_fix_with_released_lock_releases_slot(self):
        job = self.queued_fix("finished")
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}):
            with (job / ".fix.lock").open("w") as holder:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(self.dispatch()["pid"], 123)
            self.launch.assert_called_once()

    def test_queued_fixes_on_multiple_jobs_keep_running_under_cap(self):
        first = self.queued_fix("first")
        second = self.queued_fix("second")
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "4"}):
            with (first / ".fix.lock").open("w") as first_holder, \
                    (second / ".fix.lock").open("w") as second_holder:
                for holder in (first_holder, second_holder):
                    fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(capacity.list_batch(self.batch)["capacity"]["running"], 2)
                for i in range(2):
                    self.dispatch(f"new-{i}")
                    self.assertEqual(capacity.list_batch(self.batch)["capacity"]["running"], 3 + i)
                with self.assertRaisesRegex(Refused, r"KOVAN_MAX_RUNNING=4.*4 running"):
                    self.dispatch("overflow")
                self.event("first next start runner=codex")
                self.assertEqual(capacity.list_batch(self.batch)["capacity"]["running"], 4)
                self.event("second next start runner=codex")
                self.assertEqual(capacity.list_batch(self.batch)["capacity"]["running"], 4)
            self.assertEqual(capacity.list_batch(self.batch)["capacity"]["running"], 4)
            with self.assertRaisesRegex(Refused, r"KOVAN_MAX_RUNNING=4.*4 running"):
                self.dispatch("overflow")
            self.assertEqual(self.launch.call_count, 2)

    def test_queued_fix_without_lock_file_releases_slot(self):
        job = self.queued_fix("finished")
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}):
            self.assertEqual(self.dispatch()["pid"], 123)
            self.assertFalse((job / ".fix.lock").exists())

    def test_queued_fix_with_symlinked_lock_releases_slot(self):
        job = self.queued_fix("finished")
        target = job / "held.lock"
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}):
            with target.open("w") as holder:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                (job / ".fix.lock").symlink_to(target)
                self.assertEqual(self.dispatch()["pid"], 123)
                self.launch.assert_called_once()

    def test_queued_fix_with_fifo_lock_releases_slot(self):
        job = self.queued_fix("finished")
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}):
            os.mkfifo(job / ".fix.lock")
            self.assertEqual(self.dispatch()["pid"], 123)
            self.launch.assert_called_once()

    def failing_lock_open(self, error):
        """Patch the lock open only, so status records still read normally."""
        real_open = jobs.open_regular

        def open_lock(path, *args):
            if Path(path).name == ".fix.lock":
                raise error
            return real_open(path, *args)

        return patch("tools.kovan.jobs.open_regular", side_effect=open_lock)

    def test_unreadable_lock_open_error_surfaces(self):
        job = self.queued_fix("finished")
        (job / ".fix.lock").write_text("")
        failure = PermissionError(errno.EACCES, "denied")
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}), \
                self.failing_lock_open(failure):
            with self.assertRaises(PermissionError):
                capacity.fix_lock_held(job)
            # An unknown lock state must not free the slot it may be holding.
            with self.assertRaises(PermissionError):
                self.dispatch()
            self.launch.assert_not_called()

    def test_swapped_lock_open_race_releases_slot(self):
        job = self.queued_fix("finished")
        (job / ".fix.lock").write_text("")
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}), \
                self.failing_lock_open(OSError(errno.ELOOP, "loop")):
            self.assertFalse(capacity.fix_lock_held(job))
            self.assertEqual(self.dispatch()["pid"], 123)
            self.launch.assert_called_once()

    def test_queued_fix_from_previous_attempt_does_not_hold_slot(self):
        job = self.queued_fix("finished")
        self.job_status_done("finished")
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}):
            with (job / ".fix.lock").open("w") as holder:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(self.dispatch()["pid"], 123)

    def test_terminal_queued_fix_does_not_hold_slot(self):
        job = self.queued_fix("finished")
        self.event("finished next FAIL signal sig=15")
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}):
            with (job / ".fix.lock").open("w") as holder:
                fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(self.dispatch()["pid"], 123)

    def test_started_fix_holds_a_slot_past_the_window(self):
        with patch.dict(os.environ, {"KOVAN_MAX_RUNNING": "1"}):
            job = self.orphan("job")
            (job / "next.md").write_text("Change")
            self.event("job next start runner=codex", age=901)
            with self.assertRaisesRegex(Refused, r"KOVAN_MAX_RUNNING=1.*1 running"):
                self.dispatch()
            self.launch.assert_not_called()

    def test_start_after_routing_line_counts_as_start(self):
        with patch.dict(os.environ, {"KOVAN_MAX_NEW_PER_WAKE": "2"}):
            self.event('started #2059 {"action": "dispatch", "issue": 2059}', age=20)
            self.event("started #2059 start", age=10)
            self.event("other #2059 start", age=10)
            with self.assertRaisesRegex(Refused, r"2 reached.*2 starts.*0 awaiting"):
                self.dispatch()
            self.launch.assert_not_called()

    def test_invalid_environment_refuses_without_launch(self):
        for name, values in {
            "KOVAN_MAX_RUNNING": ("0", "1.5"),
            "KOVAN_MAX_NEW_PER_WAKE": ("-1", ""),
            "KOVAN_WAKE_SECONDS": ("59", "86401", "invalid"),
        }.items():
            for value in values:
                with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}):
                    with self.assertRaisesRegex(Refused, name):
                        self.dispatch()
        self.launch.assert_not_called()
        self.assertEqual(list(self.path.iterdir()), [])

    def test_competing_dispatches_share_the_last_slot(self):
        self.fill_slots(7)
        ready = threading.Barrier(2)
        competing_batch = Batch(self.path, "http://prom.invalid", "/configured/fix",
                                self.batch.plan_date)

        def select(*args):
            ready.wait(timeout=5)
            return self.select.return_value

        def dispatch(batch, name):
            try:
                return batch.dispatch(2059, "exact-spec", "Change", name)["job"]
            except Refused as error:
                self.assertRegex(str(error), r"KOVAN_MAX_RUNNING=8.*8 running")
                return None

        self.select.side_effect = select
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(dispatch, self.batch, "first")
            second = pool.submit(dispatch, competing_batch, "second")
            admitted = {first.result(timeout=5), second.result(timeout=5)}
        self.assertIn(admitted, ({"first", None}, {"second", None}))
        self.launch.assert_called_once()

    def test_mcp_list_returns_existing_job_fields_and_capacity(self):
        self.job("active")
        self.job("finished", "DONE no-commits")
        self.event("active #2059 start")
        registered = {}

        class FakeMCPServer:
            def __init__(self, name):
                pass

            def tool(self, structured_output=False):
                def register(function):
                    registered[function.__name__] = function
                    return function
                return register

        mcp = types.ModuleType("mcp")
        mcp_server = types.ModuleType("mcp.server")
        mcp_server.MCPServer = FakeMCPServer
        with patch.dict(sys.modules, {"mcp": mcp, "mcp.server": mcp_server}):
            sys.modules.pop("tools.kovan.server", None)
            server = importlib.import_module("tools.kovan.server")
            server.create_server(self.batch)
        self.assertEqual(registered["list"](), {"ok": True, "result": {
            "jobs": self.batch.list(),
            "capacity": {
                "running": 1, "free": 7, "max_running": 8, "started_in_window": 1,
                "max_new_per_wake": 10, "window_seconds": 900, "awaiting_start": 0,
            },
        }})
        self.event('pending #2059 {"action": "dispatch", "issue": 2059}', age=10)
        self.assertEqual(registered["list"](), {"ok": True, "result": {
            "jobs": self.batch.list(),
            "capacity": {
                "running": 1, "free": 7, "max_running": 8, "started_in_window": 1,
                "max_new_per_wake": 10, "window_seconds": 900, "awaiting_start": 1,
            },
        }})
