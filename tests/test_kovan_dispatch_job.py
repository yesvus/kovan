"""Exercise shell dispatch with a local stand-in for run-job.sh."""

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile
import time
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "tools/kovan/dispatch-job.sh"


class DispatchJobTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.batch = self.root / "day-test"
        self.batch.mkdir()
        self.batch.chmod(0o2755)
        self.cwd = self.batch
        self.job = self.batch / "job-1"
        self.script = Path(shutil.copy2(SCRIPT, self.root))
        for name in ("repository.sh", "board.sh", "accounting.sh"):
            shutil.copy2(SCRIPT.with_name(name), self.root)
        self.write_prompts(self.batch)
        self.launched = self.root / "launched"
        self.runner = self.root / "run-job.sh"
        self.write_runner(
            """#!/usr/bin/env bash
set -eu
printf '%s\\n' "$@" "$KOVAN_BATCH_DIR" "$KOVAN_BATCH_DATE"
cat "$KOVAN_BATCH_DIR/$1/scope.md"
if IFS= read -r line; then
  exit 1
fi
touch "$LAUNCHED"
printf '2026-11-28T00:00:00Z %s #%s start author=runner:model\\n' "$1" "$2" > "$KOVAN_BATCH_DIR/$1/status"
"""
        )
        self.env = dict(
            os.environ, KOVAN_BATCH_DATE="20261128", LAUNCHED=str(self.launched),
            KOVAN_ACCEPT_TIMEOUT_SECONDS="2",
        )
        self.env.pop("KOVAN_BATCH_DIR", None)
        self.env.pop("KOVAN_GITHUB_BROKER", None)
        self.env.pop("KOVAN_PUSH_URL", None)
        self.env["PATH"] = f"{self.root}:{self.env['PATH']}"
        self.env["BOARD_STATUS"] = "Todo"
        self.gh_calls = self.root / "gh-calls"
        self.env["GH_CALLS"] = str(self.gh_calls)
        gh = self.root / "gh"
        gh.write_text(r"""#!/usr/bin/env bash
set -eu
printf '%s %s %s %s %s\n' "$1" "$2" "$5" "$7" "$9" >> "$GH_CALLS"
[[ $# == 13 && $1 == api && $2 == graphql && $3 == --paginate ]]
[[ $4 == -f && $5 == owner=yesvus && $6 == -f && $7 == repo=* ]]
[[ $8 == -F && $9 == number=+([0-9]) && ${10} == -f && ${11} == *projectItems* ]]
[[ ${12} == --jq && ${13} == *'.project.number == 5'* ]]
case $BOARD_STATUS in
  error) exit 1 ;;
  no-item) exit 0 ;;
  malformed) printf 'null\n' ;;
  OPEN\|*) printf '%s\n' "$BOARD_STATUS" ;;
  *) printf 'OPEN|ITEM|PROJECT|FIELD|%s|Triage=triage|Todo=todo\n' "$BOARD_STATUS" ;;
esac
""")
        gh.chmod(0o755)
        git = self.root / "git"
        git.write_text(r"""#!/usr/bin/env bash
set -eu
[[ ${5} == -C && ${7} == remote && ${8} == get-url && ${*: -1} == origin ]]
printf 'https://github.com/yesvus/%s.git\n' "${6##*/}"
""")
        git.chmod(0o755)

    def write_prompts(self, directory):
        for name in ("author.md", "review.md"):
            (directory / name).write_text("Work on {{ISSUE}} in {{BRANCH}}.\n")

    def write_runner(self, script):
        self.runner.write_text(script)
        self.runner.chmod(0o755)

    def dispatch(self, scope, *extra, model="model"):
        return subprocess.run(
            [self.script, self.job.name, "2178", "runner", model, *extra],
            input=scope, text=True, capture_output=True, check=False,
            cwd=self.cwd, env=self.env, timeout=5, umask=0o022,
        )

    def test_missing_batch_files_refuse_before_issue_lookup(self):
        accounting = self.root / "accounting.sh"
        author = self.batch / "author.md"
        for missing in ((accounting,), (author,), (accounting, author)):
            with self.subTest(missing=missing):
                for path in missing:
                    path.unlink()
                result = self.dispatch("scope\n")
                names = ", ".join(path.name for path in missing)
                self.assertNotEqual(result.returncode, 0, result)
                self.assertEqual(result.stderr, f"not dispatched job-1: missing batch files: {names}\n")
                self.assertFalse(self.job.exists())
                self.assertFalse(self.gh_calls.exists())
                self.assertFalse(self.launched.exists())
                shutil.copy2(SCRIPT.with_name("accounting.sh"), self.root)
                self.write_prompts(self.batch)

    def test_accounting_helpers_are_optional(self):
        for name in (
            "job_usage.py", "run_accounting.py", "routing.py", "routing.json",
            "stats.py", "tiers.py",
        ):
            self.assertFalse((self.root / name).exists())
        result = self.dispatch("Implement the scoped change.\n")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "started job-1\n")
        self.assertEqual(result.stderr, "")
        self.await_launch()

    def test_new_id(self):
        # Exercise both the working-directory default and an explicit override.
        for explicit in (False, True):
            with self.subTest(explicit=explicit):
                if explicit:
                    self.batch = self.root / "override"
                    self.batch.mkdir()
                    self.write_prompts(self.batch)
                    self.job = self.batch / "job-1"
                    self.env["KOVAN_BATCH_DIR"] = "../override"
                    self.launched.unlink()
                result = self.dispatch("Implement the scoped change.\n")
                self.assertEqual(result.returncode, 0, result)
                self.assertEqual(result.stdout, "started job-1\n")
                self.assertEqual(result.stderr, "")
                self.assertEqual(stat.S_IMODE(self.job.stat().st_mode), 0o700)
                deadline = time.monotonic() + 5
                while not self.launched.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(self.launched.exists())
                self.assertEqual(
                    (self.job / "nohup").read_text().splitlines(),
                    ["job-1", "2178", "runner", "model", "opencode", "opencode-go/deepseek-v4.1-flash",
                     str(self.batch), "20261128", "Implement the scoped change."],
                )

    def test_triage_status_skips_dispatch(self):
        for repository in ("yesvus/ops", "yesvus/birted"):
            with self.subTest(repository=repository):
                self.env["BOARD_STATUS"] = "Triage"
                args = () if repository == "yesvus/ops" else ("--repo", repository)
                result = self.dispatch("scope\n", *args)
                self.assertEqual(result.returncode, 0, result)
                self.assertEqual(result.stdout, "skipped job-1: triage\n")
                event = (self.batch / "events.log").read_text().splitlines()[-1]
                self.assertTrue(event.endswith(" job-1 #2178 SKIP triage"), event)
                self.assertFalse(self.job.exists())
                self.assertFalse(self.launched.exists())
        self.assertEqual(self.gh_calls.read_text().splitlines(), [
            "api graphql owner=yesvus repo=ops number=2178",
            "api graphql owner=yesvus repo=birted number=2178",
        ])

    def test_issue_off_project_dispatches(self):
        self.env["BOARD_STATUS"] = "no-item"
        result = self.dispatch("scope\n")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "started job-1\n")
        self.await_launch()

    def test_unavailable_board_status_refuses_dispatch(self):
        for response in ("error", "malformed", "OPEN|ITEM|PROJECT|FIELD|Triage"):
            with self.subTest(response=response):
                self.env["BOARD_STATUS"] = response
                self.assert_refused("scope\n", "issue status unavailable")
                self.assertFalse(self.job.exists())
                self.assertFalse(self.launched.exists())
        self.assertEqual(len(self.gh_calls.read_text().splitlines()), 3)

    def test_broker_mode_refuses_without_board_status(self):
        kgh_calls = self.root / "kgh-calls"
        kgh = self.root / "kgh"
        kgh.write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' \"$*\" >> \"$KGH_CALLS\"\n"
            "printf 'false\\n'\n"
        )
        kgh.chmod(0o755)
        shutil.copy2(SCRIPT.with_name("github_broker.py"), self.root)
        self.env["KOVAN_GITHUB_BROKER"] = "1"
        self.env["KGH_CALLS"] = str(kgh_calls)
        for board_status in ("Todo", "Triage"):
            with self.subTest(board_status=board_status):
                self.env["BOARD_STATUS"] = board_status
                self.assert_refused("scope\n", "issue status unavailable in broker mode")
                self.assertFalse(self.job.exists())
                self.assertFalse(kgh_calls.exists())
                self.assertFalse(self.gh_calls.exists())

    def test_branch_suffix(self):
        result = self.dispatch("Implement the scoped change.\n", "--suffix", "s3")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "started job-1\n")
        self.assertEqual(result.stderr, "")
        self.await_launch()
        self.assertEqual(
            (self.job / "nohup").read_text().splitlines(),
            ["job-1", "2178", "runner", "model", "opencode", "opencode-go/deepseek-v4.1-flash", "s3",
             str(self.batch), "20261128", "Implement the scoped change."],
        )

    def test_branch_suffix_with_repo(self):
        result = self.dispatch("scope\n", "--suffix", "s3", "--repo", "yesvus/titiz")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "started job-1\n")
        self.await_launch()
        self.assertEqual(
            (self.job / "nohup").read_text().splitlines(),
            ["job-1", "2178", "runner", "model", "opencode", "opencode-go/deepseek-v4.1-flash", "s3",
             str(self.batch), "20261128", "scope"],
        )
        self.assertEqual((self.job / "repo").read_text(), "yesvus/titiz\n")

    def test_refuses_invalid_suffix_arguments(self):
        usage = ("expected id, issue and either --class task-class or runner and model, "
                 "optionally followed by --suffix name, --repo owner/name and --base branch")
        for extra, reason in (
            (("--suffix",), usage),
            (("--suffix", ""), usage),
            (("--suffix", "S3"), "invalid branch suffix"),
            (("--suffix", "-x"), "invalid branch suffix"),
            (("--repo", "yesvus/titiz", "--suffix", "s3"), usage),
            (("--base",), usage),
            (("--base", ""), usage),
            (("--base", "parent", "--base", "other"), usage),
            (("--class", "exact-spec"), usage),
        ):
            with self.subTest(extra=extra):
                self.assert_refused("scope\n", reason, *extra)

    def test_passes_base_with_or_without_suffix_and_repo(self):
        for prefix in ((), ("--suffix", "s3", "--repo", "yesvus/titiz")):
            with self.subTest(prefix=prefix):
                if prefix:
                    self.job = self.batch / "job-2"
                    self.launched.unlink()
                result = self.dispatch("scope\n", *prefix, "--base", "feature/parent")
                self.assertEqual(result.returncode, 0, result)
                self.await_launch()
                suffix = ["s3"] if prefix else []
                self.assertEqual(
                    (self.job / "nohup").read_text().splitlines(),
                    [self.job.name, "2178", "runner", "model", "opencode", "opencode-go/deepseek-v4.1-flash",
                     *suffix, "--base", "feature/parent", str(self.batch), "20261128", "scope"],
                )

    def test_refuses_carbon_models(self):
        for model in ("gemini-4-carbon-high", "opencode-go/Gemini-4-Carbon"):
            with self.subTest(model=model):
                result = self.dispatch(
                    "scope\n", model=model,
                )
                self.assertNotEqual(result.returncode, 0, result)
                self.assertEqual(
                    result.stdout,
                    "not dispatched job-1: model is not routed: gemini-4-carbon\n",
                )
                self.assertEqual(result.stderr, "")
                self.assertFalse(self.job.exists())
                self.assertFalse(self.launched.exists())

    def test_explicit_carbon_model_refuses_before_checkout_and_triage(self):
        self.env["BOARD_STATUS"] = "error"
        for model in ("gemini-4-carbon-high", "opencode-go/Gemini-4-Carbon"):
            with self.subTest(model=model):
                result = self.dispatch("scope\n", "--repo", "yesvus/kule", model=model)
                self.assertNotEqual(result.returncode, 0, result)
                self.assertEqual(
                    result.stdout,
                    "not dispatched job-1: model is not routed: gemini-4-carbon\n",
                )
                self.assertEqual(result.stderr, "")
                self.assertFalse(self.job.exists())
                self.assertFalse(self.launched.exists())
        self.assertFalse(self.gh_calls.exists())

    def await_launch(self):
        deadline = time.monotonic() + 5
        while not self.launched.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(self.launched.exists())

    def test_invokes_sweep_before_launch(self):
        swept = self.root / "swept"
        seen = self.root / "swept-seen"
        sweep = self.root / "sweep-tmp.sh"
        sweep.write_text(
            '#!/bin/sh\n'
            'test ! -e "$LAUNCHED" && printf "%s\\n" "$KOVAN_BATCH_DIR" >&2\n'
            'sleep 0.5\n'
            'printf "swept\\n" > "$SWEPT"\n'
        )
        sweep.chmod(0o755)
        self.env["SWEPT"] = str(swept)
        self.env["SWEPT_SEEN"] = str(seen)
        self.write_runner(
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            '[[ -f "$SWEPT" ]] || exit 41\n'
            'cat "$SWEPT" > "$SWEPT_SEEN"\n'
            'touch "$LAUNCHED"\n'
            "printf '2026-11-28T00:00:00Z %s #%s start author=runner:model\\n' "
            '"$1" "$2" > "$KOVAN_BATCH_DIR/$1/status"\n'
        )
        result = self.dispatch("scope\n")
        self.assertEqual((result.returncode, result.stderr), (0, f"{self.batch}\n"))
        self.assertEqual(result.stdout, "started job-1\n")
        self.assertTrue(self.launched.exists())
        self.assertEqual(seen.read_text(), "swept\n")

    def test_invokes_worktree_sweep_after_tmp_sweep_and_ignores_failure(self):
        order = self.root / "sweep-order"
        sweep_tmp = self.root / "sweep-tmp.sh"
        sweep_tmp.write_text(
            '#!/bin/sh\n'
            'printf "tmp %s\\n" "$KOVAN_BATCH_DIR" >> "$SWEEP_ORDER"\n'
        )
        sweep_tmp.chmod(0o755)
        sweep_wt = self.root / "sweep-worktrees.sh"
        sweep_wt.write_text(
            '#!/bin/sh\n'
            'printf "wt %s\\n" "$KOVAN_BATCH_DIR" >> "$SWEEP_ORDER"\n'
            'exit 1\n'
        )
        sweep_wt.chmod(0o755)
        self.env["SWEEP_ORDER"] = str(order)
        result = self.dispatch("scope\n")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "started job-1\n")
        self.assertIn("dispatch: sweep-worktrees.sh failed", result.stderr)
        self.assertEqual(
            order.read_text(),
            f"tmp {self.batch}\nwt {self.batch}\n",
        )

    def test_runner_refusal_releases_id(self):
        for message in ("SKIP issue in review", "FAIL setup rc=1"):
            with self.subTest(message=message):
                self.write_runner(
                    "#!/bin/sh\n"
                    f"printf '2026-11-28T00:00:00Z %s #%s {message}\\n' "
                    '"$1" "$2" > "$KOVAN_BATCH_DIR/$1/status"\n'
                )
                self.assert_refused("scope\n", message)
                self.assertFalse(self.job.exists())

    def test_runner_refusal_keeps_id_while_runner_is_alive(self):
        pid_file = self.root / "runner.pid"
        self.write_runner(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' \"$$\" > \"$RUNNER_PID_FILE\"\n"
            "printf '2026-11-28T00:00:00Z %s #%s FAIL setup rc=1\\n' "
            '"$1" "$2" > "$KOVAN_BATCH_DIR/$1/status"\n'
            "exec sleep 3\n"
        )
        self.env["RUNNER_PID_FILE"] = str(pid_file)
        self.env["KOVAN_ACCEPT_TIMEOUT_SECONDS"] = "1"
        result = self.dispatch("scope\n")
        try:
            self.assertNotEqual(result.returncode, 0, result)
            self.assertIn("cleanup pending", result.stdout)
            self.assertTrue(self.job.is_dir())
        finally:
            if pid_file.exists():
                try:
                    os.kill(int(pid_file.read_text()), 15)
                except ProcessLookupError:
                    pass

    def test_runner_exits_before_acceptance(self):
        self.write_runner("#!/bin/sh\nexit 23\n")
        self.assert_refused("scope\n", "runner exited without acceptance (exit 23)")
        self.assertFalse(self.job.exists())

    def test_acceptance_timeout_keeps_id(self):
        self.write_runner("#!/bin/sh\nexec sleep 2\n")
        self.env["KOVAN_ACCEPT_TIMEOUT_SECONDS"] = "1"
        result = self.dispatch("scope\n")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "started job-1 (acceptance not yet confirmed)\n")
        self.assertEqual((self.job / "scope.md").read_text(), "scope\n")

    def test_existing_id(self):
        self.job.mkdir()
        self.assert_refused("initial scope\n", "job directory already exists")
        self.assertEqual(list(self.job.iterdir()), [])
        scope = self.job / "scope.md"
        scope.write_text("original\n")
        self.assert_refused("replacement\n", "job directory already exists")
        self.assertEqual(scope.read_text(), "original\n")
        self.assertEqual(list(self.job.iterdir()), [scope])

    def test_empty_stdin(self):
        self.assert_refused("", "scope is empty")
        self.assertFalse(self.job.exists())

    def test_failed_scope_write(self):
        cat = self.root / "cat"
        cat.write_text("#!/bin/sh\nprintf partial\nprintf 'write failed\\n' >&2\nexit 1\n")
        cat.chmod(0o755)
        self.env["PATH"] = f"{self.root}:{self.env['PATH']}"
        self.assert_refused("scope\n", "could not write scope")
        self.assertFalse(self.job.exists())

    def dispatch_raw(self, scope, *args, env=None):
        return subprocess.run(
            [self.script, *args],
            input=scope, text=True, capture_output=True, check=False,
            cwd=self.cwd, env=self.env if env is None else env, timeout=5, umask=0o022,
        )

    def test_dispatch_by_class_resolves_runner_and_model(self):
        routing_stub = self.root / "routing.py"
        routing_stub.write_text(
            "import os, sys\n"
            "assert os.environ.get('KOVAN_PROMETHEUS_URL') == 'http://prom.invalid'\n"
            "assert sys.argv[1] == 'mechanical-multi-file'\n"
            "print('codex gpt-6-luna roster first choice')\n"
        )
        self.write_runner(
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            'printf "%s\\n" "$@" "$KOVAN_TASK_CLASS"\n'
            'touch "$LAUNCHED"\n'
            "printf '2026-11-28T00:00:00Z %s #%s start author=%s:%s class=%s\\n' "
            '"$1" "$2" "$3" "$4" "$KOVAN_TASK_CLASS" > "$KOVAN_BATCH_DIR/$1/status"\n'
        )
        env = dict(self.env, KOVAN_PROMETHEUS_URL="http://prom.invalid")
        result = self.dispatch_raw(
            "scope\n", self.job.name, "2482", "--class", "mechanical-multi-file",
            "--suffix", "s1", "--repo", "yesvus/titiz", "--base", "main", env=env,
        )
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "started job-1\n")
        self.await_launch()
        self.assertEqual(
            (self.job / "nohup").read_text().splitlines(),
            ["job-1", "2482", "codex", "gpt-6-luna", "opencode", "opencode-go/deepseek-v4.1-flash",
             "s1", "--base", "main", "mechanical-multi-file"],
        )
        self.assertFalse((self.batch / "events.log").exists())

    def test_dispatch_by_class_reports_stderr_when_routing_raises(self):
        routing_stub = self.root / "routing.py"
        routing_stub.write_text(
            "import urllib.error\n"
            "raise urllib.error.URLError('quota fetch failed')\n"
        )
        result = self.dispatch_raw(
            "scope\n", self.job.name, "2482", "--class", "exact-spec",
        )
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(
            result.stdout,
            "not dispatched job-1: urllib.error.URLError: "
            "<urlopen error quota fetch failed>\n",
        )
        self.assertNotIn("Traceback", result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertFalse(self.job.exists())
        self.assertFalse(self.launched.exists())

    def test_dispatch_by_class_reports_exit_code_without_stderr(self):
        routing_stub = self.root / "routing.py"
        routing_stub.write_text("raise SystemExit(3)\n")
        result = self.dispatch_raw(
            "scope\n", self.job.name, "2482", "--class", "exact-spec",
        )
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "not dispatched job-1: routing failed (exit 3)\n")
        self.assertFalse(self.job.exists())

    def test_dispatch_by_class_parses_stdout_when_routing_warns(self):
        routing_stub = self.root / "routing.py"
        routing_stub.write_text(
            "import sys\n"
            "print('warning: quota cache stale', file=sys.stderr)\n"
            "print('codex gpt-6-luna routing table')\n"
        )
        self.write_runner(
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            'printf "%s\\n" "$@"\n'
            'touch "$LAUNCHED"\n'
            "printf '2026-11-28T00:00:00Z %s #%s start author=%s:%s\\n' "
            '"$1" "$2" "$3" "$4" > "$KOVAN_BATCH_DIR/$1/status"\n'
        )
        result = self.dispatch_raw(
            "scope\n", self.job.name, "2482", "--class", "exact-spec",
        )
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "started job-1\n")
        self.assertEqual(result.stderr, "warning: quota cache stale\n")
        self.await_launch()
        self.assertEqual(
            (self.job / "nohup").read_text().splitlines(),
            ["job-1", "2482", "codex", "gpt-6-luna", "opencode", "opencode-go/deepseek-v4.1-flash"],
        )

    def test_dispatch_by_class_refuses_when_prometheus_url_unset(self):
        shutil.copy2(SCRIPT.with_name("routing.py"), self.root)
        shutil.copy2(SCRIPT.with_name("routing.json"), self.root)
        env = dict(self.env)
        env.pop("KOVAN_PROMETHEUS_URL", None)
        result = self.dispatch_raw(
            "scope\n", self.job.name, "2482", "--class", "exact-spec", env=env,
        )
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "not dispatched job-1: KOVAN_PROMETHEUS_URL is not set\n")
        self.assertFalse(self.job.exists())
        self.assertFalse(self.launched.exists())

    def test_dispatch_by_class_refuses_unknown_class(self):
        shutil.copy2(SCRIPT.with_name("routing.py"), self.root)
        shutil.copy2(SCRIPT.with_name("routing.json"), self.root)
        env = dict(self.env, KOVAN_PROMETHEUS_URL="http://prom.invalid")
        result = self.dispatch_raw(
            "scope\n", self.job.name, "2482", "--class", "no-such-class", env=env,
        )
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("unknown or non-dispatchable task class", result.stdout)
        self.assertFalse(self.job.exists())

    def test_dispatch_by_class_refuses_invalid_arguments(self):
        usage = ("expected id, issue and either --class task-class or runner and model, "
                 "optionally followed by --suffix name, --repo owner/name and --base branch")
        for args in (
            (self.job.name, "2482", "--class"),
            (self.job.name, "2482", "--class", ""),
            (self.job.name, "2482", "--class", "--suffix"),
            (self.job.name, "2482", "--unknown", "model"),
        ):
            with self.subTest(args=args):
                result = self.dispatch_raw("scope\n", *args)
                self.assertNotEqual(result.returncode, 0, result)
                self.assertEqual(result.stdout, f"not dispatched job-1: {usage}\n")
                self.assertFalse(self.job.exists())

    def test_explicit_override_logs_override_and_reason(self):
        self.write_runner(
            "#!/usr/bin/env bash\n"
            "set -eu\n"
            'printf "%s\\n" "$KOVAN_TASK_CLASS"\n'
            'touch "$LAUNCHED"\n'
            "printf '2026-11-28T00:00:00Z %s #%s start author=%s:%s class=%s\\n' "
            '"$1" "$2" "$3" "$4" "$KOVAN_TASK_CLASS" > "$KOVAN_BATCH_DIR/$1/status"\n'
        )
        self.env["KOVAN_OVERRIDE_REASON"] = "retry after timeout"
        result = self.dispatch("scope\n")
        self.assertEqual(result.returncode, 0, result)
        self.await_launch()
        self.assertEqual((self.job / "nohup").read_text().splitlines(), ["override"])
        events = (self.batch / "events.log").read_text().splitlines()
        self.assertEqual(len(events), 1)
        self.assertIn("override", events[0])
        self.assertNotIn("override reason missing", events[0])
        payload = json.loads(events[0].split(" #2178 ", 1)[1])
        self.assertEqual(payload["action"], "dispatch")
        self.assertTrue(payload["override"])
        self.assertEqual(payload["reason"], "retry after timeout")

    def test_explicit_override_warns_when_reason_missing(self):
        self.env.pop("KOVAN_OVERRIDE_REASON", None)
        result = self.dispatch("scope\n")
        self.assertEqual(result.returncode, 0, result)
        self.await_launch()
        events = (self.batch / "events.log").read_text().splitlines()
        self.assertEqual(len(events), 2)
        self.assertIn("override", events[0])
        self.assertIn("WARN override reason missing", events[1])

    def test_prereview_env_disable_and_override(self):
        self.env["KOVAN_PREREVIEW"] = "none"
        result = self.dispatch("scope\n")
        self.assertEqual(result.returncode, 0, result)
        self.await_launch()
        self.assertEqual(
            (self.job / "nohup").read_text().splitlines()[:6],
            ["job-1", "2178", "runner", "model", "none", "none"],
        )

        self.job = self.batch / "job-2"
        self.launched.unlink()
        self.env["KOVAN_PREREVIEW"] = "codex gpt-6-luna"
        result = self.dispatch("scope\n")
        self.assertEqual(result.returncode, 0, result)
        self.await_launch()
        self.assertEqual(
            (self.job / "nohup").read_text().splitlines()[:6],
            ["job-2", "2178", "runner", "model", "codex", "gpt-6-luna"],
        )

        self.job = self.batch / "job-3"
        self.launched.unlink()
        self.env["KOVAN_PREREVIEW"] = "codex"
        result = self.dispatch("scope\n")
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(
            result.stdout,
            'not dispatched job-3: invalid KOVAN_PREREVIEW (expected none or "<runner> <model>")\n',
        )
        self.assertFalse(self.launched.exists())

    def assert_refused(self, scope, reason, *extra):
        result = self.dispatch(scope, *extra)
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, f"not dispatched job-1: {reason}\n")
        self.assertEqual(result.stderr, "")
        self.assertFalse(self.launched.exists())
