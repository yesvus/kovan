"""Exercise the launcher accounting rows with bounded and failed samplers."""

import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest

from test_kovan_run_fix import KovanRunFixFixture
from test_kovan_run_job import PR, SCRIPT, KovanRunJobMixin


def install_signalling_flock(bin_dir, ledger):
    stub = bin_dir / "flock"
    flock = shlex.quote(shutil.which("flock"))
    stub.write_text(
        f'#!/bin/bash\n{flock} "$@" || exit $?\n'
        f'if [[ $1 == */.{ledger}.lock && ! -e $0.signalled ]]; then\n'
        '  touch "$0.signalled"\n'
        '  kill -TERM "$PPID"\n'
        '  exit 143\n'
        'fi\n'
    )
    stub.chmod(0o755)


def install_failing_then_signalling_flock(bin_dir, ledger):
    stub = bin_dir / "flock"
    flock = shlex.quote(shutil.which("flock"))
    stub.write_text(
        '#!/bin/bash\n'
        f'if [[ $1 == */.{ledger}.lock && ! -e $0.signalled ]]; then\n'
        '  touch "$0.signalled"\n'
        '  kill -TERM "$PPID"\n'
        '  exit 1\n'
        'fi\n'
        f'exec {flock} "$@"\n'
    )
    stub.chmod(0o755)


class JobAccountingTest(KovanRunJobMixin):
    def test_signal_after_outcome_write_keeps_one_row(self):
        def wrap_launcher(batch, bin_dir, command):
            install_signalling_flock(bin_dir, "outcomes")
            return command

        result, row = self.run_job("success", wrap_launcher=wrap_launcher)
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assertEqual((row["outcome"], row["pr"]), ("pr", PR))

    def test_signal_after_failed_outcome_write_retries_once(self):
        def wrap_launcher(batch, bin_dir, command):
            install_failing_then_signalling_flock(bin_dir, "outcomes")
            return command

        result, row = self.run_job("success", wrap_launcher=wrap_launcher)
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assertEqual((row["outcome"], row["stage"], row["pr"]), ("interrupted", "signal", PR))
        self.assertEqual(row["exit_code"], 143)

    def test_signal_during_post_pr_quota_preserves_pr_and_head(self):
        def wrap_launcher(batch, bin_dir, command):
            (batch / "run_accounting.py").write_text(
                "import os, signal\n"
                "def quota_fields(*args):\n"
                '    os.kill(int(os.environ["TEST_LAUNCHER_PID"]), signal.SIGTERM)\n'
                "    return {}\n"
            )
            return ["bash", "-c", 'export TEST_LAUNCHER_PID=$$; exec "$@"', "launcher", *command]

        result, row = self.run_job("success", installed=True, wrap_launcher=wrap_launcher)
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assertEqual((row["outcome"], row["stage"], row["pr"]), ("interrupted", "signal", PR))
        self.assertEqual(row["exit_code"], 143)
        self.assertRegex(row["head"], r"^[0-9a-f]{40,64}$")


class ShellAccountingTest(unittest.TestCase):
    def run_writer(self, writer, quota_code, *, shorten_timeout=False, retry=False):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "job1").mkdir()
            (root / "job1/status").write_text(
                "2026-11-28T00:00:00Z job1 #7 DONE pr=https://github.com/yesvus/ops/pull/42\n",
            )
            (root / "job_usage.py").write_text(
                'def job_usage(*args): return {"input_tokens": 0, "output_tokens": 12}\n',
            )
            (root / "run_accounting.py").write_text(quota_code)
            ledger = root / f"{writer}.jsonl"
            if retry:
                # Include invalid JSON and valid JSON that is not a ledger row.
                ledger.write_text("invalid\nnull\n")
            if shorten_timeout:
                # Exercise GNU timeout with a short deadline only in the timeout case.
                timeout = root / "timeout"
                timeout.write_text(
                    f'#!/bin/bash\n[[ $2 == 125 ]] && set -- "$1" .1 "${{@:3}}"\n'
                    f'exec {shlex.quote(shutil.which("timeout"))} "$@"\n',
                )
                timeout.chmod(0o755)
            subprocess.run(
                ["bash", "-euc", '''
                    source "$1"
                    J=$2 tool_dir=$2 id=job1 d=$2/job1 wt=$2/job1/wt
                    name=f1 issue=7 repository=yesvus/ops runner=codex model=test-model
                    at=$runner am=$model log=$d/f1.log rc=9
                    started_at=2026-11-28T00:00:00Z
                    worker_started_at=$started_at worker_finished_at=2026-11-28T00:00:01Z
                    write_row() {
                        case $3 in
                            rounds) record_round "$rc" ;;
                            outcomes) record failed author https://github.com/yesvus/ops/pull/42 ;;
                        esac
                    }
                    write_row "$@"
                    if [[ $4 == retry ]]; then
                        rc=143 accounting_signal=1
                        write_row "$@"
                        started_at=2026-11-28T00:00:01Z worker_started_at=2026-11-28T00:00:01Z
                        write_row "$@"
                    fi
                ''', "accounting-test", str(SCRIPT.with_name("accounting.sh")), str(root), writer,
                 "retry" if retry else ""],
                env={**os.environ, "PATH": f"{root}:{os.environ['PATH']}"},
                capture_output=True, text=True, timeout=5, check=True,
            )
            if retry:
                return [json.loads(line) for line in ledger.read_text().splitlines()[2:]]
            return json.loads(ledger.read_text())

    def test_retry_keeps_first_row_and_distinct_attempt_appends(self):
        for writer in ("rounds", "outcomes"):
            with self.subTest(writer=writer):
                rows = self.run_writer(writer, "def quota_fields(*args): return {}\n", retry=True)
                self.assertEqual([(row["started_at"], row["exit_code"]) for row in rows], [
                    ("2026-11-28T00:00:00Z", 9),
                    ("2026-11-28T00:00:01Z", 143),
                ])

    def test_quota_timeout_preserves_token_counts(self):
        for writer in ("rounds", "outcomes"):
            with self.subTest(writer=writer):
                row = self.run_writer(writer, "import time\ntime.sleep(30)\n", shorten_timeout=True)
                self.assertEqual((row["tokens_in"], row["tokens_out"]), (0, 12))
                self.assertIsNone(row["tokens_reason"])
                self.assertEqual(row["quota_delta"], {})
                self.assertEqual(row["quota_reason"], "quota_timeout")

    def test_append_after_partial_line_starts_on_fresh_line(self):
        for writer in ("rounds", "outcomes"):
            with self.subTest(writer=writer), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "job1").mkdir()
                (root / "job1/status").write_text(
                    "2026-11-28T00:00:00Z job1 #7 DONE pr=https://github.com/yesvus/ops/pull/42\n",
                )
                (root / "job_usage.py").write_text(
                    'def job_usage(*args): return {"input_tokens": 0, "output_tokens": 12}\n',
                )
                (root / "run_accounting.py").write_text("def quota_fields(*args): return {}\n")
                ledger = root / f"{writer}.jsonl"
                first_row = {
                    "job": "prior", "runner": "codex", "model": "test-model",
                    "outcome": "pr", "stage": "pr",
                    "started_at": "2026-11-28T00:00:00Z", "finished_at": "2026-11-28T00:00:01Z",
                }
                fragment = '{"job":"x","sta'
                ledger.write_text(json.dumps(first_row) + "\n" + fragment, encoding="utf-8")
                subprocess.run(
                    ["bash", "-euc", '''
                        source "$1"
                        J=$2 tool_dir=$2 id=job1 d=$2/job1 wt=$2/job1/wt
                        name=f1 issue=7 repository=yesvus/ops runner=codex model=test-model
                        at=$runner am=$model log=$d/f1.log rc=0
                        started_at=2026-11-28T00:01:00Z
                        worker_started_at=$started_at worker_finished_at=2026-11-28T00:01:01Z
                        case $3 in
                            rounds) record_round "$rc" ;;
                            outcomes) record pr pr https://github.com/yesvus/ops/pull/42 ;;
                        esac
                    ''', "accounting-test", str(SCRIPT.with_name("accounting.sh")), str(root), writer],
                    capture_output=True, text=True, timeout=5, check=True,
                )
                raw_lines = ledger.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(raw_lines), 3)
                self.assertEqual(json.loads(raw_lines[0])["job"], "prior")
                self.assertEqual(raw_lines[1], fragment)
                self.assertEqual(json.loads(raw_lines[2])["job"], "job1")

    def test_killed_quota_helper_still_records_known_fields(self):
        for writer in ("rounds", "outcomes"):
            with self.subTest(writer=writer):
                row = self.run_writer(writer, "import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n")
                self.assertEqual(row["job"], "job1")
                self.assertEqual(row["pr"], "https://github.com/yesvus/ops/pull/42")
                self.assertEqual((row["runner"], row["model"], row["exit_code"]), ("codex", "test-model", 9))
                self.assertEqual(row["started_at"], "2026-11-28T00:00:00Z")
                self.assertIsNotNone(row["finished_at"])
                self.assertIsNone(row["quota_delta"])
                self.assertEqual(row["quota_reason"], "quota_helper_failed")
                self.assertEqual(row["tokens_out"], 12)


class FixAccountingTest(KovanRunFixFixture):
    def test_signal_after_round_write_keeps_one_row(self):
        install_signalling_flock(self.bin_dir, "rounds")
        (self.job_dir / "fix1.md").write_text("Fix prompt\n")
        result = self._run("job1", "fix1", "codex", "test-model", extra={"KOVAN_FIX_TIMEOUT": "02h"})
        rows = [json.loads(line) for line in (self.batch / "rounds.jsonl").read_text().splitlines()]
        self.assertEqual([(row["round"], row["exit_code"]) for row in rows], [("fix1", 0)])
        self.assertEqual(result.returncode, 143, result.stderr)
        self.assertTrue(any(" timeout=02h kill_after=30s" in event for event in self._events()))

    def test_signal_after_failed_round_write_retries_once(self):
        install_failing_then_signalling_flock(self.bin_dir, "rounds")
        (self.job_dir / "fix1.md").write_text("Fix prompt\n")
        result = self._run("job1", "fix1", "codex", "test-model")
        rows = [json.loads(line) for line in (self.batch / "rounds.jsonl").read_text().splitlines()]
        self.assertEqual([(row["round"], row["exit_code"]) for row in rows], [("fix1", 143)])
        self.assertEqual(result.returncode, 143, result.stderr)

    def test_records_round_usage_with_and_without_sampler(self):
        for index, runner in enumerate(("codex", "agy", "opencode"), start=1):
            name = f"fix{index}"
            (self.job_dir / f"{name}.md").write_text("Fix prompt\n")
            result = self._run("job1", name, runner, "test-model", fix_name=name, installed=index == 1)
            self.assertEqual(result.returncode, 0, result.stderr)
        rounds = [json.loads(line) for line in (self.batch / "rounds.jsonl").read_text().splitlines()]
        self.assertEqual([(row["round"], row["runner"], row["exit_code"]) for row in rounds],
                         [("fix1", "codex", 0), ("fix2", "agy", 0), ("fix3", "opencode", 0)])
        self.assertEqual([row["tokens_reason"] for row in rounds],
                         ["usage_unavailable", "not_reported", "not_reported"])

    def test_signal_interrupts_quota_wait_and_preserves_usage(self):
        for name in ("run-fix.sh", "repository.sh", "board.sh", "accounting.sh"):
            shutil.copy2(SCRIPT.with_name(name), self.batch)
        (self.job_dir / "fix1.md").write_text("Fix prompt\n")
        (self.batch / "job_usage.py").write_text(
            'def job_usage(*args): return {"input_tokens": 0, "output_tokens": 12}\n',
        )
        marker = self.batch / "quota-started"
        (self.batch / "run_accounting.py").write_text(
            "import time\nfrom pathlib import Path\n"
            f"def quota_fields(*args):\n    Path({str(marker)!r}).touch()\n    time.sleep(60)\n",
        )
        with subprocess.Popen(
            [str(self.batch / "run-fix.sh"), "job1", "fix1", "codex", "test-model"],
            cwd=self.root, env=self._env("success"), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        ) as process:
            try:
                deadline = time.monotonic() + 10
                while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                self.assertTrue(marker.exists(), "quota helper did not start")
                process.terminate()
                process.communicate(timeout=10)
                self.assertEqual(process.returncode, 143)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=5)
        row = json.loads((self.batch / "rounds.jsonl").read_text())
        self.assertEqual(row["exit_code"], 143)
        self.assertEqual(row["tokens_out"], 12)
        self.assertEqual(row["quota_reason"], "signal")
        self.assertEqual(sum(" job1 fix1 end " in line for line in self._events()), 1)
