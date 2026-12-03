"""Exercise the batch-local Kovan service with offline fixtures."""

import fcntl
import importlib
import json
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tools.kovan.jobs import (
    EVENT_KINDS,
    ISTANBUL,
    MAX_WAIT_SECONDS,
    Batch,
    launch,
    plan_valid,
    validate_id,
)
from tools.kovan.routing import MODELS, Refused, quota


def usage(codex_short=12, codex_week=15, agy_short=20, agy_week=25):
    return {"codex": {"five_hour": codex_short, "seven_day": codex_week},
            "antigravity": {"gemini-5h": agy_short, "gemini-weekly": agy_week}}


class BatchTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory)
        now = datetime(2026, 11, 27, 12, tzinfo=UTC)
        clock = self.enterContext(patch("tools.kovan.jobs.datetime", wraps=datetime))
        clock.now.return_value = now
        self.batch = Batch(directory, "http://prom.invalid", "/configured/fix",
                           now - timedelta(minutes=1))
        self.launch = self.enterContext(patch("tools.kovan.jobs.launch", return_value=123))
        self.fetch = self.enterContext(patch("tools.kovan.jobs.quota", return_value=usage()))

    def dispatch(self, **kwargs):
        return self.batch.dispatch(2059, "exact-spec", "One concrete change", "job-1", **kwargs)

    def test_window_edges(self):
        plan = datetime(2026, 11, 27, 10, tzinfo=ISTANBUL)
        self.assertFalse(plan_valid(plan - timedelta(seconds=1), plan))
        self.assertTrue(plan_valid(plan, plan))
        self.assertTrue(plan_valid(datetime(2026, 11, 28, 4, 59, tzinfo=UTC), plan))
        self.assertFalse(plan_valid(datetime(2026, 11, 28, 5, tzinfo=UTC), plan))
        self.assertFalse(plan_valid(plan, None))
        self.assertFalse(plan_valid(plan, plan.replace(tzinfo=None)))

    def test_id_validation_and_closed_window(self):
        for bad in ("", "../no", "/absolute", "UPPER", "ok\n", "-start", "a" * 32):
            with self.subTest(bad=bad), self.assertRaises(Refused):
                validate_id(bad)
        self.assertEqual(validate_id("a" * 31), "a" * 31)
        self.batch.plan_date = None
        with self.assertRaisesRegex(Refused, "no active"):
            self.dispatch()
        with self.assertRaisesRegex(Refused, "no active"):
            self.batch.fix("job-1", "fix-1", "Change")
        self.fetch.assert_not_called()
        self.launch.assert_not_called()

    def test_quota_unreadable_dispatch_refusal(self):
        with patch("tools.kovan.jobs.quota", wraps=quota), patch(
            "tools.kovan.routing.urlopen", side_effect=OSError
        ), self.assertRaisesRegex(Refused, "quota is unavailable"):
            self.dispatch()
        self.assertFalse((self.path / "job-1").exists())
        self.launch.assert_not_called()

    def test_route_is_dry_run(self):
        self.batch.route("exact-spec")
        self.assertEqual(list(self.path.iterdir()), [])
        self.launch.assert_not_called()

    def test_override_is_validated_and_logged(self):
        for model, reason in (("other", "a reason"), ("gpt-6-luna", "  "),
                              ("Haiku subagent", "a reason")):
            with self.subTest(model=model), self.assertRaises(Refused):
                self.dispatch(model=model, reason=reason)
        self.fetch.return_value = usage(codex_short=86)
        with self.assertRaisesRegex(Refused, "above 85%"):
            self.dispatch(model="gpt-6-luna", reason="Use an alternate model")
        self.fetch.return_value = usage()
        self.launch.assert_not_called()
        reason = "A rerun needs diagnostics\nFollow the same scope"
        self.assertEqual(self.dispatch(model="gpt-6-luna", reason=reason)["pid"], 123)
        event = (self.path / "events.log").read_text().splitlines()
        self.assertEqual(len(event), 1)
        self.assertEqual(json.loads(event[0].split(maxsplit=3)[3]), {
            "action": "dispatch", "issue": 2059, "override": True, "runner": "codex",
            "model": "gpt-6-luna", "reason": reason,
        })
        self.assertEqual((self.path / "job-1/scope.md").read_text(), "One concrete change")
        self.assertEqual(self.launch.call_args.args[0][1:],
                         ["job-1", "2059", "codex", "gpt-6-luna", "none", "none"])
        self.assertRegex(self.launch.call_args.kwargs["env"]["KOVAN_BATCH_DATE"], r"^[0-9]{8}$")
        with self.assertRaisesRegex(Refused, "already exists"):
            self.dispatch()
        self.launch.assert_called_once()

    def test_duplicate_job_race_refuses(self):
        def competing_dispatch(*args):
            (self.path / "job-1").mkdir()
            return usage()

        self.fetch.side_effect = competing_dispatch
        with self.assertRaisesRegex(Refused, "already exists"):
            self.dispatch()
        self.launch.assert_not_called()
        self.assertFalse((self.path / "job-1/scope.md").exists())

    def test_status_and_list_read_matching_records(self):
        self.dispatch()
        (self.path / "nogh").mkdir()
        (self.path / "job-1/status").write_text("timestamp job-1 #2059 FAIL setup rc=7\n")
        with (self.path / "events.log").open("a") as log:
            log.write("timestamp job-10 #1 DONE no-commits\n")
        (self.path / "outcomes.jsonl").write_text(
            '{"job":"job-1","outcome":"failed","pr":null}\n{"job":"job-2"'
        )
        state = self.batch.status("job-1")
        self.assertEqual(state["exit_code"], 7)
        self.assertEqual(state["outcomes"][0]["outcome"], "failed")
        self.assertEqual(len(state["events"]), 1)
        self.assertEqual(self.batch.list(), [state])
        (self.path / "link").symlink_to(self.path / "job-1")
        with self.assertRaises(Refused):
            self.batch.status("link")

    def test_dispatch_records_failed_launch(self):
        self.launch.side_effect = FileNotFoundError("runner missing")
        with self.assertRaisesRegex(Refused, "failed to launch job job-1"):
            self.dispatch()
        state = self.batch.status("job-1")
        self.assertTrue(state["status"].endswith("job-1 #2059 FAIL launch rc=1"))
        self.assertEqual(state["events"][-1], state["status"])
        self.assertEqual(state["exit_code"], 1)
        self.assertTrue((self.path / "job-1/scope.md").is_file())

    def test_dispatch_records_window_closing_after_reservation(self):
        with patch.object(self.batch, "check_window",
                          side_effect=[None, None, Refused("no active check-in plan")]):
            with self.assertRaisesRegex(Refused, "failed to launch job job-1"):
                self.dispatch()
        self.launch.assert_not_called()
        self.assertEqual(self.batch.status("job-1")["exit_code"], 1)

    def finished_job(self):
        job = self.path / "job-1"
        worktree = job / "wt"
        worktree.mkdir(parents=True)
        (worktree / ".git").write_text("gitdir: /fixture\n")
        (job / "status").write_text("timestamp job-1 #2059 DONE no-commits\n")
        return job

    def test_fix_uses_helper_contract_and_releases_lock_before_launch(self):
        job = self.finished_job()
        with (job / ".fix.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            with self.assertRaisesRegex(Refused, "already running"):
                self.batch.fix("job-1", "fix-1", "Adjust the test")
        self.launch.assert_not_called()
        helper = self.path / "fake-fix"
        helper.write_text("""#!/usr/bin/env python3
import fcntl
import json
import os
import sys
from pathlib import Path

batch = Path(os.environ["KOVAN_BATCH_DIR"])
job_id, name, runner, model = sys.argv[1:]
job = batch / job_id
with (job / ".fix.lock").open("r+") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    (batch / "call.json").write_text(json.dumps({
        "args": sys.argv[1:], "cwd": str(Path.cwd()), "batch": str(batch),
        "spec": (job / f"{name}.md").read_text(), "stdin": sys.stdin.read(),
    }))
""")
        helper.chmod(0o700)
        self.batch.fix_helper = helper
        self.launch.side_effect = launch
        processes = []
        popen = subprocess.Popen

        def start(*args, **kwargs):
            process = popen(*args, **kwargs)
            processes.append(process)
            return process

        # Capture the child while still exercising the real detached launcher.
        with patch("tools.kovan.jobs.subprocess.Popen", side_effect=start):
            result = self.batch.fix("job-1", "fix-1", "Adjust the test")
        self.assertEqual(processes[0].wait(timeout=5), 0)
        self.assertEqual(result["pid"], processes[0].pid)
        self.assertEqual(result["runner"], "opencode")
        self.assertEqual(result["model"], MODELS["deepseek"]["model"])
        self.assertEqual(json.loads((self.path / "call.json").read_text()), {
            "args": ["job-1", "fix-1", result["runner"], result["model"]],
            "cwd": str(self.batch.directory), "batch": str(self.batch.directory), "spec": "Adjust the test", "stdin": "",
        })

    def test_fix_refuses_existing_spec_and_dangling_symlink(self):
        job = self.finished_job()
        (job / "existing.md").write_text("Original spec")
        (job / "symlink.md").symlink_to(job / "missing")
        for name in ("existing", "symlink"):
            with self.subTest(name=name), self.assertRaisesRegex(Refused, "spec already exists"):
                self.batch.fix("job-1", name, "Replacement")
        self.assertEqual((job / "existing.md").read_text(), "Original spec")
        self.assertFalse((job / "missing").exists())
        self.launch.assert_not_called()

    def test_fix_refuses_name_colliding_with_job_files(self):
        job = self.finished_job()
        (job / "push.log").write_text("push diagnostics")
        (job / "claim.log").write_text("claim diagnostics")
        for name in ("push", "claim"):
            with self.subTest(name=name), self.assertRaisesRegex(Refused, "collides"):
                self.batch.fix("job-1", name, "Replacement")
        with self.assertRaises(Refused):
            self.batch.fix("job-1", "wt", "Replacement")
        for name in ("push", "claim", "wt"):
            self.assertFalse((job / f"{name}.md").exists())
        self.assertEqual((job / "push.log").read_text(), "push diagnostics")
        self.launch.assert_not_called()

    def test_fix_override_checks_quota_and_records_reason(self):
        self.finished_job()
        with self.assertRaisesRegex(Refused, "requires a reason"):
            self.batch.fix("job-1", "fix-1", "Change", model="gpt-6-luna")
        self.fetch.return_value = usage(codex_short=86)
        with self.assertRaisesRegex(Refused, "above 85%"):
            self.batch.fix("job-1", "fix-1", "Change", model="gpt-6-luna", reason="Diagnostics")
        self.launch.assert_not_called()
        self.fetch.return_value = usage()
        result = self.batch.fix("job-1", "fix-1", "Change", model="gpt-6-luna", reason="Diagnostics")
        self.assertEqual(result["runner"], "codex")
        self.assertEqual(result["model"], "gpt-6-luna")
        event = self.batch.status("job-1")["events"][-1]
        self.assertEqual(json.loads(event.split(maxsplit=3)[3]), {
            "action": "fix", "override": True, "runner": "codex",
            "model": "gpt-6-luna", "reason": "Diagnostics",
        })

    def test_fix_records_failed_launch_without_changing_job_status(self):
        job = self.finished_job()
        status = (job / "status").read_text()
        self.launch.side_effect = FileNotFoundError("helper missing")
        with self.assertRaisesRegex(Refused, "failed to launch fix job-1/fix-1"):
            self.batch.fix("job-1", "fix-1", "Adjust the test")
        self.assertEqual((job / "fix-1.md").read_text(), "Adjust the test")
        self.assertEqual((job / "status").read_text(), status)
        state = self.batch.status("job-1")
        self.assertEqual(state["exit_code"], 0)
        self.assertTrue(state["events"][-1].endswith("job-1 fix-1 FAIL launch rc=1"))

    def test_helper_status_lines_preserve_original_job_exit_code(self):
        job = self.finished_job()
        with (job / "status").open("a") as status:
            status.write("timestamp job-1 fix-1 FAIL worker rc=7\n")
        state = self.batch.status("job-1")
        self.assertEqual(state["exit_code"], 0)
        self.assertEqual(state["status"], "timestamp job-1 fix-1 FAIL worker rc=7")

    def test_fix_refuses_running_job(self):
        job = self.path / "job-1"
        worktree = job / "wt"
        worktree.mkdir(parents=True)
        (worktree / ".git").write_text("gitdir: /fixture\n")
        (job / "status").write_text("timestamp job-1 #2059 RUN setup\n")
        with self.assertRaisesRegex(Refused, "job is still running"):
            self.batch.fix("job-1", "fix-1", "Adjust the test")
        (job / "status").unlink()
        with self.assertRaisesRegex(Refused, "job is still running"):
            self.batch.fix("job-1", "fix-1", "Adjust the test")
        self.launch.assert_not_called()

    def test_events_missing_log_and_cursor_pagination(self):
        self.batch.plan_date = None
        self.assertEqual(self.batch.events(), {"events": [], "cursor": 0})
        log = self.path / "events.log"
        lines = [
            "2026-11-28T08:00:00Z n28d #2183 start author=codex:gpt-5.4 reviewer=none:none\n",
            "2026-11-28T08:01:00Z n28d #2183 author rc=0\n",
            "2026-11-28T08:02:00Z n28d #2183 DONE pr=https://github.com/yesvus/ops/pull/2190 Review: Titiz on the PR.\n",
        ]
        log.write_text("".join(lines[:2]))
        first = self.batch.events(since=0, limit=1)
        self.assertEqual(first["cursor"], 1)
        self.assertEqual([item["seq"] for item in first["events"]], [1])
        self.assertEqual(first["events"][0]["kind"], "start")

        second = self.batch.events(since=first["cursor"])
        self.assertEqual(second["cursor"], 2)
        self.assertEqual([item["seq"] for item in second["events"]], [2])
        self.assertEqual(second["events"][0]["kind"], "author_exit")
        self.assertEqual(self.batch.events(since=second["cursor"]), {"events": [], "cursor": 2})

        with log.open("a") as handle:
            handle.write(lines[2])
        third = self.batch.events(since=second["cursor"])
        self.assertEqual(third["cursor"], 3)
        self.assertEqual([item["seq"] for item in third["events"]], [3])
        self.assertEqual(third["events"][0]["kind"], "done")

    def test_events_classify_each_kind_and_failed_flag(self):
        cases = [
            ("2026-11-28T08:00:00Z n28d #2183 start author=codex:gpt-5.4 reviewer=none:none",
             "2026-11-28T08:00:00Z", "n28d", "#2183 start author=codex:gpt-5.4 reviewer=none:none",
             "start", False),
            ("2026-11-28T08:01:00Z n28d #2183 author rc=0",
             "2026-11-28T08:01:00Z", "n28d", "#2183 author rc=0", "author_exit", False),
            ("2026-11-28T08:01:30Z n28d #2183 author rc=124",
             "2026-11-28T08:01:30Z", "n28d", "#2183 author rc=124", "author_exit", True),
            ("2026-11-28T08:02:00Z n28d #2183 DONE pr=https://github.com/yesvus/ops/pull/2190 Review: Titiz on the PR.",
             "2026-11-28T08:02:00Z", "n28d",
             "#2183 DONE pr=https://github.com/yesvus/ops/pull/2190 Review: Titiz on the PR.",
             "done", False),
            ("2026-11-28T08:02:30Z n28d #2183 DONE no-commits",
             "2026-11-28T08:02:30Z", "n28d", "#2183 DONE no-commits", "done", False),
            ("2026-11-28T08:03:00Z n28d #2183 SKIP claimed by someone else",
             "2026-11-28T08:03:00Z", "n28d", "#2183 SKIP claimed by someone else", "skip", False),
            ("2026-11-28T08:04:00Z n28d #2183 FAIL author rc=1",
             "2026-11-28T08:04:00Z", "n28d", "#2183 FAIL author rc=1", "fail", True),
            ("2026-11-27T12:00:00+00:00 n28d #2183 FAIL launch rc=1",
             "2026-11-27T12:00:00+00:00", "n28d", "#2183 FAIL launch rc=1", "fail", True),
            ("2026-11-27T12:00:01+00:00 n28d fix-1 FAIL launch rc=1",
             "2026-11-27T12:00:01+00:00", "n28d", "fix-1 FAIL launch rc=1", "fail", True),
            ("2026-11-28T08:05:00Z n28d fix-1 FAIL dirty-worktree",
             "2026-11-28T08:05:00Z", "n28d", "fix-1 FAIL dirty-worktree", "fail", True),
            ("2026-11-28T08:05:30Z n28d #2183 WARN outcome comment failed",
             "2026-11-28T08:05:30Z", "n28d", "#2183 WARN outcome comment failed", "warn", False),
            ("2026-11-28T08:06:00Z n28d fix-1 queued",
             "2026-11-28T08:06:00Z", "n28d", "fix-1 queued", "queued", False),
            ("2026-11-28T08:06:30Z n28d fix-1 start runner=codex model=gpt-5.4 branch=day/2183-20261128",
             "2026-11-28T08:06:30Z", "n28d",
             "fix-1 start runner=codex model=gpt-5.4 branch=day/2183-20261128",
             "fix_start", False),
            ("2026-11-28T08:07:00Z n28d fix-1 end rc=0",
             "2026-11-28T08:07:00Z", "n28d", "fix-1 end rc=0", "fix_end", False),
            ("2026-11-28T08:07:30Z n28d fix-1 end rc=143",
             "2026-11-28T08:07:30Z", "n28d", "fix-1 end rc=143", "fix_end", True),
            ("2026-11-28T08:08:00Z n28d fix-1 pushed commits=1",
             "2026-11-28T08:08:00Z", "n28d", "fix-1 pushed commits=1", "pushed", False),
            ("2026-11-28T08:08:30Z n28d fix-1 no-commit",
             "2026-11-28T08:08:30Z", "n28d", "fix-1 no-commit", "no_commit", False),
            ('2026-11-27T12:00:00+00:00 n28d #2183 {"action": "dispatch", "issue": 2183, "override": false}',
             "2026-11-27T12:00:00+00:00", "n28d",
             '#2183 {"action": "dispatch", "issue": 2183, "override": false}', "other", False),
            ("2026-11-28T08:09:00Z n28d #2183 custom step rc=2",
             "2026-11-28T08:09:00Z", "n28d", "#2183 custom step rc=2", "other", True),
            ("unstructured note", None, None, "unstructured note", "other", False),
        ]
        (self.path / "events.log").write_text("\n".join(row[0] for row in cases) + "\n")
        result = self.batch.events()
        self.assertEqual(result["cursor"], len(cases))
        self.assertEqual(len(result["events"]), len(cases))
        for seq, (event, (_, expected_time, expected_job, expected_text, kind, failed)) in enumerate(
            zip(result["events"], cases), start=1
        ):
            with self.subTest(seq=seq, kind=kind):
                self.assertEqual(event, {
                    "seq": seq,
                    "time": expected_time,
                    "job": expected_job,
                    "text": expected_text,
                    "kind": kind,
                    "failed": failed,
                })
        tested_kinds = {row[4] for row in cases}
        self.assertEqual(tested_kinds, {kind for kind, _ in EVENT_KINDS} | {"other"})

    def test_events_preserve_lines_without_valid_timestamp(self):
        lines = [
            "plain diagnostic message",
            "2026-13-45T99:00:00Z n28a start",
            "2026-11-28T08:00:00Z n28d #2183 start author=codex:gpt-5.4 reviewer=none:none",
        ]
        (self.path / "events.log").write_text("\n".join(lines) + "\n")
        result = self.batch.events()
        self.assertEqual(result["cursor"], 3)
        self.assertEqual(
            [(item["time"], item["job"], item["text"], item["kind"]) for item in result["events"]],
            [
                (None, None, "plain diagnostic message", "other"),
                (None, None, "2026-13-45T99:00:00Z n28a start", "other"),
                ("2026-11-28T08:00:00Z", "n28d",
                 "#2183 start author=codex:gpt-5.4 reviewer=none:none", "start"),
            ],
        )

    def test_events_skips_partial_last_line_until_completed(self):
        log = self.path / "events.log"
        log.write_text(
            "2026-11-28T08:00:00Z n28d #2183 start author=codex:gpt-5.4 reviewer=none:none\n"
            "2026-11-28T08:01:00Z n28d #2183 autho"
        )
        first = self.batch.events()
        self.assertEqual(first["cursor"], 1)
        self.assertEqual([item["seq"] for item in first["events"]], [1])
        self.assertEqual(self.batch.events(since=1), {"events": [], "cursor": 1})
        with self.assertRaisesRegex(Refused, "beyond the end"):
            self.batch.events(since=2)

        with log.open("a") as handle:
            handle.write("r rc=0\n")
        second = self.batch.events(since=1)
        self.assertEqual(second["cursor"], 2)
        self.assertEqual(second["events"][0]["seq"], 2)
        self.assertEqual(second["events"][0]["kind"], "author_exit")
        self.assertFalse(second["events"][0]["failed"])

    def test_events_wait_returns_early_on_append_from_other_thread(self):
        log = self.path / "events.log"
        log.write_text("2026-11-28T08:00:00Z n28d #2183 start author=codex:gpt-5.4 reviewer=none:none\n")
        entered_wait = threading.Event()
        real_sleep = time.sleep

        def notify_and_sleep(seconds):
            entered_wait.set()
            real_sleep(seconds)

        def appender():
            if entered_wait.wait(timeout=2):
                with log.open("a") as handle:
                    handle.write("2026-11-28T08:01:00Z n28d #2183 author rc=0\n")

        writer = threading.Thread(target=appender)
        writer.start()
        try:
            started = time.monotonic()
            with patch("tools.kovan.jobs.sleep", side_effect=notify_and_sleep):
                result = self.batch.events(since=1, wait_seconds=5)
            elapsed = time.monotonic() - started
        finally:
            writer.join(timeout=2)

        self.assertTrue(entered_wait.is_set())
        self.assertLess(elapsed, 2.0)
        self.assertEqual(result["cursor"], 2)
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(result["events"][0]["kind"], "author_exit")

    def test_server_exposes_events_tool(self):
        tools = {}

        class FakeMCPServer:
            def __init__(self, name):
                self.name = name

            def tool(self, structured_output=False):
                def register(fn):
                    tools[fn.__name__] = fn
                    return fn
                return register

        fake_mcp = types.ModuleType("mcp")
        fake_mcp_server = types.ModuleType("mcp.server")
        fake_mcp_server.MCPServer = FakeMCPServer
        with patch.dict(sys.modules, {"mcp": fake_mcp, "mcp.server": fake_mcp_server}):
            sys.modules.pop("tools.kovan.server", None)
            server = importlib.import_module("tools.kovan.server")
            server.create_server(self.batch)
            sys.modules.pop("tools.kovan.server", None)

        self.assertIn("wait_runs", tools)
        self.assertIn("events", tools)
        self.assertEqual(tools["events"](), {"ok": True, "result": {"events": [], "cursor": 0}})
        refused = tools["events"](since=-1)
        self.assertFalse(refused["ok"])
        self.assertIn("since", refused["error"])

    def test_events_wait_times_out_and_caps_at_max_wait(self):
        for requested, expected_wait in ((2, 2), (120, MAX_WAIT_SECONDS)):
            with self.subTest(requested=requested):
                now = [100.0]
                slept = []

                def fake_sleep(seconds):
                    slept.append(seconds)
                    now[0] += seconds

                with patch("tools.kovan.jobs.monotonic", side_effect=lambda: now[0]), patch(
                    "tools.kovan.jobs.sleep", side_effect=fake_sleep
                ):
                    result = self.batch.events(since=0, wait_seconds=requested)
                self.assertEqual(result, {"events": [], "cursor": 0})
                self.assertAlmostEqual(sum(slept), expected_wait, places=6)

    def test_events_refusals(self):
        for bad_since in (-1, 0.5, "0", True, False, None):
            with self.subTest(bad_since=bad_since), self.assertRaisesRegex(Refused, "since"):
                self.batch.events(since=bad_since)
        for bad_wait in (-1, 0.5, "1", True, False, None):
            with self.subTest(bad_wait=bad_wait), self.assertRaisesRegex(Refused, "wait_seconds"):
                self.batch.events(wait_seconds=bad_wait)
        for bad_limit in (0, -5, 1.5, "10", True, False, None):
            with self.subTest(bad_limit=bad_limit), self.assertRaisesRegex(Refused, "limit"):
                self.batch.events(limit=bad_limit)

        with self.assertRaisesRegex(Refused, "beyond the end"):
            self.batch.events(since=1)
        (self.path / "events.log").write_text("2026-11-28T08:00:00Z n28d #2183 author rc=0\n")
        with self.assertRaisesRegex(Refused, "beyond the end"):
            self.batch.events(since=2)

        (self.path / "events.log").unlink()
        (self.path / "events.log").mkdir()
        with self.assertRaisesRegex(Refused, "regular files"):
            self.batch.events()
