"""Exercise finished job worktree sweeping against temporary git repos."""

import datetime
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "tools/kovan/sweep-worktrees.sh"


def iso_days_ago(days):
    ts = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    return ts.strftime("%Y-%m-%dT%H:%M:%SZ")


class SweepWorktreesTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.checkout = self.root / "ops"
        self.checkout.mkdir()
        self.batch = self.root / "day-20261204"
        self.batch.mkdir()
        self._git(self.checkout, "init", "-q", "-b", "main")
        self._git(self.checkout, "config", "user.name", "Test")
        self._git(self.checkout, "config", "user.email", "test@example.invalid")
        (self.checkout / "README.md").write_text("base\n", encoding="utf-8")
        self._git(self.checkout, "add", "README.md")
        self._git(self.checkout, "commit", "-q", "-m", "init")
        self.env = dict(
            os.environ,
            KOVAN_BATCH_DIR=str(self.batch),
            KOVAN_WORKTREE_SWEEP_DAYS="2",
        )
        self.env.pop("KOVAN_PR_STATE_CMD", None)

    @staticmethod
    def _git(cwd, *args):
        return subprocess.run(
            ["git", "-C", str(cwd), *args],
            text=True,
            capture_output=True,
            check=True,
        )

    def make_job(
        self,
        job_id,
        *,
        issue=100,
        pr_url=None,
        days_ago=3.0,
        extra_status=(),
        status_lines=None,
    ):
        job = self.batch / job_id
        job.mkdir()
        wt = job / "wt"
        branch = f"day/{issue}-{job_id}"
        self._git(self.checkout, "worktree", "add", "-q", "-b", branch, str(wt), "main")
        (job / "scope.md").write_text("scope\n", encoding="utf-8")
        (job / "summary.md").write_text("summary\n", encoding="utf-8")
        (job / "log.txt").write_text("log\n", encoding="utf-8")
        if status_lines is None:
            stamp = iso_days_ago(days_ago)
            lines = [f"{stamp} {job_id} #{issue} start author=codex:m reviewer=none:none"]
            if pr_url is not None:
                lines.append(
                    f"{stamp} {job_id} #{issue} DONE pr={pr_url} Review: Titiz on the PR."
                )
            lines.extend(extra_status)
        else:
            lines = list(status_lines)
        (job / "status").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return job

    def sweep(self, *args, **overrides):
        env = {**self.env, **overrides}
        result = subprocess.run(
            [str(SCRIPT), *args],
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result)
        return result.stderr

    def test_removes_merged_old_worktree_via_outcomes_and_keeps_job_files(self):
        pr_url = "https://github.com/yesvus/ops/pull/401"
        job = self.make_job("job-merged", issue=401, pr_url=pr_url, days_ago=3.0)
        outcomes = self.batch / "outcomes.jsonl"
        outcomes.write_text(
            json.dumps({"job": "job-merged", "pr": pr_url, "outcome": "pr"}) + "\n"
            + json.dumps({"job": "job-merged", "pr": pr_url, "pr_state": "merged"}) + "\n",
            encoding="utf-8",
        )
        stderr = self.sweep()
        self.assertIn("removed 1 worktrees", stderr)
        self.assertFalse((job / "wt").exists())
        self.assertTrue((job / "status").is_file())
        self.assertTrue((job / "summary.md").is_file())
        self.assertTrue((job / "scope.md").is_file())
        self.assertTrue((job / "log.txt").is_file())
        wt_list = self._git(self.checkout, "worktree", "list", "--porcelain").stdout
        self.assertNotIn(str(job / "wt"), wt_list)

    def test_removes_closed_old_worktree_via_marker_and_positional_arg(self):
        pr_url = "https://github.com/yesvus/ops/pull/402"
        job = self.make_job("job-closed", issue=402, pr_url=pr_url, days_ago=3.0)
        (job / "pr-state").write_text("closed\n", encoding="utf-8")
        env = dict(self.env)
        env.pop("KOVAN_BATCH_DIR", None)
        result = subprocess.run(
            [str(SCRIPT), str(self.batch)],
            env=env,
            text=True,
            capture_output=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("removed 1 worktrees", result.stderr)
        self.assertFalse((job / "wt").exists())
        self.assertTrue((job / "status").is_file())

    def test_pr_state_cmd_hook_handles_merged_open_and_failure(self):
        merged_url = "https://github.com/yesvus/ops/pull/410"
        open_url = "https://github.com/yesvus/ops/pull/411"
        fail_url = "https://github.com/yesvus/ops/pull/412"
        j_merged = self.make_job("job-hook-merged", issue=410, pr_url=merged_url, days_ago=3.0)
        j_open = self.make_job("job-hook-open", issue=411, pr_url=open_url, days_ago=3.0)
        j_fail = self.make_job("job-hook-fail", issue=412, pr_url=fail_url, days_ago=3.0)
        hook = self.root / "pr-state-hook.sh"
        hook.write_text(
            "#!/usr/bin/env bash\n"
            'case "$1" in\n'
            f'  "{merged_url}") echo merged ;;\n'
            f'  "{open_url}") echo open ;;\n'
            f'  "{fail_url}") exit 1 ;;\n'
            '  *) echo "" ;;\n'
            "esac\n",
            encoding="utf-8",
        )
        hook.chmod(0o755)
        stderr = self.sweep(KOVAN_PR_STATE_CMD=str(hook))
        self.assertIn("removed 1 worktrees", stderr)
        self.assertFalse((j_merged / "wt").exists())
        self.assertTrue((j_open / "wt").is_dir())
        self.assertTrue((j_fail / "wt").is_dir())

    def test_keeps_unknown_pr_state_without_hook(self):
        pr_url = "https://github.com/yesvus/ops/pull/420"
        job = self.make_job("job-unknown", issue=420, pr_url=pr_url, days_ago=3.0)
        (self.batch / "outcomes.jsonl").write_text(
            json.dumps({"job": "job-unknown", "pr": pr_url, "outcome": "pr"}) + "\n",
            encoding="utf-8",
        )
        stderr = self.sweep()
        self.assertIn("removed 0 worktrees", stderr)
        self.assertTrue((job / "wt").is_dir())

    def test_keeps_dirty_worktrees(self):
        url_mod = "https://github.com/yesvus/ops/pull/430"
        url_untracked = "https://github.com/yesvus/ops/pull/431"
        j_mod = self.make_job("job-dirty-mod", issue=430, pr_url=url_mod, days_ago=3.0)
        j_untracked = self.make_job("job-dirty-new", issue=431, pr_url=url_untracked, days_ago=3.0)
        (j_mod / "pr-state").write_text("merged\n", encoding="utf-8")
        (j_untracked / "pr-state").write_text("merged\n", encoding="utf-8")
        (j_mod / "wt" / "README.md").write_text("modified\n", encoding="utf-8")
        (j_untracked / "wt" / "untracked.txt").write_text("new\n", encoding="utf-8")
        stderr = self.sweep()
        self.assertIn("removed 0 worktrees", stderr)
        self.assertTrue((j_mod / "wt").is_dir())
        self.assertTrue((j_untracked / "wt").is_dir())

    def test_keeps_recent_jobs_and_jobs_with_recent_fix_status(self):
        url_recent = "https://github.com/yesvus/ops/pull/440"
        url_recent_fix = "https://github.com/yesvus/ops/pull/441"
        j_recent = self.make_job("job-recent", issue=440, pr_url=url_recent, days_ago=0.5)
        j_fix = self.make_job(
            "job-recent-fix",
            issue=441,
            pr_url=url_recent_fix,
            days_ago=3.0,
            extra_status=[f"{iso_days_ago(0.2)} job-recent-fix fix1 pushed commits=1 head=abc123"],
        )
        (j_recent / "pr-state").write_text("merged\n", encoding="utf-8")
        (j_fix / "pr-state").write_text("merged\n", encoding="utf-8")
        stderr = self.sweep()
        self.assertIn("removed 0 worktrees", stderr)
        self.assertTrue((j_recent / "wt").is_dir())
        self.assertTrue((j_fix / "wt").is_dir())

    def test_keeps_jobs_with_alive_process_cwd_pid_or_fix_lock(self):
        url_cwd = "https://github.com/yesvus/ops/pull/450"
        url_pid = "https://github.com/yesvus/ops/pull/451"
        url_lock = "https://github.com/yesvus/ops/pull/452"
        url_dead = "https://github.com/yesvus/ops/pull/453"
        j_cwd = self.make_job("job-alive-cwd", issue=450, pr_url=url_cwd, days_ago=3.0)
        j_pid = self.make_job("job-alive-pid", issue=451, pr_url=url_pid, days_ago=3.0)
        j_lock = self.make_job("job-alive-lock", issue=452, pr_url=url_lock, days_ago=3.0)
        j_dead = self.make_job("job-done-dead", issue=453, pr_url=url_dead, days_ago=3.0)
        for job in (j_cwd, j_pid, j_lock, j_dead):
            (job / "pr-state").write_text("merged\n", encoding="utf-8")

        with subprocess.Popen(
            [sys.executable, "-c", 'import sys; print("ready", flush=True); sys.stdin.read()'],
            cwd=j_cwd / "wt",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as cwd_proc, subprocess.Popen(
            [sys.executable, "-c", 'import sys; print("ready", flush=True); sys.stdin.read()'],
            cwd=self.root,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as pid_proc:
            try:
                self.assertEqual(cwd_proc.stdout.readline(), "ready\n")
                self.assertEqual(pid_proc.stdout.readline(), "ready\n")
                (j_pid / "fix1.pid").write_text(f"{pid_proc.pid}\n", encoding="utf-8")
                with (j_lock / ".fix.lock").open("ab") as lock_file:
                    fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    stderr = self.sweep()
                self.assertIn("removed 1 worktrees", stderr)
                self.assertTrue((j_cwd / "wt").is_dir())
                self.assertTrue((j_pid / "wt").is_dir())
                self.assertTrue((j_lock / "wt").is_dir())
                self.assertFalse((j_dead / "wt").exists())
            finally:
                cwd_proc.stdin.close()
                pid_proc.stdin.close()

    def test_keeps_job_with_batch_scoped_runner_process_alive(self):
        pr_url = "https://github.com/yesvus/ops/pull/460"
        job = self.make_job("job-runner-live", issue=460, pr_url=pr_url, days_ago=3.0)
        (job / "pr-state").write_text("merged\n", encoding="utf-8")
        fake_runner = self.root / "run-job.sh"
        fake_runner.write_text(
            "#!/usr/bin/env bash\n"
            'echo ready\n'
            'read -r _\n',
            encoding="utf-8",
        )
        fake_runner.chmod(0o755)
        with subprocess.Popen(
            [str(fake_runner), "job-runner-live", "460"],
            cwd=self.root,
            env={**os.environ, "KOVAN_BATCH_DIR": str(self.batch)},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        ) as runner:
            try:
                self.assertEqual(runner.stdout.readline(), "ready\n")
                stderr = self.sweep()
                self.assertIn("removed 0 worktrees", stderr)
                self.assertTrue((job / "wt").is_dir())
            finally:
                runner.stdin.close()

    def test_keeps_job_without_done_pr_status(self):
        stamp = iso_days_ago(3.0)
        job = self.make_job(
            "job-no-pr",
            issue=470,
            status_lines=[
                f"{stamp} job-no-pr #470 start author=codex:m reviewer=none:none",
                f"{stamp} job-no-pr #470 DONE no-commits",
            ],
        )
        (job / "pr-state").write_text("merged\n", encoding="utf-8")
        stderr = self.sweep()
        self.assertIn("removed 0 worktrees", stderr)
        self.assertTrue((job / "wt").is_dir())

    def test_rejects_invalid_days_and_skips_when_locked(self):
        pr_url = "https://github.com/yesvus/ops/pull/480"
        job = self.make_job("job-guard", issue=480, pr_url=pr_url, days_ago=3.0)
        (job / "pr-state").write_text("merged\n", encoding="utf-8")
        for bad in ("", "0", "-1", "1.5", "two"):
            with self.subTest(bad=bad):
                stderr = self.sweep(KOVAN_WORKTREE_SWEEP_DAYS=bad)
                self.assertIn("must be a positive integer", stderr)
                self.assertTrue((job / "wt").is_dir())
        with (self.batch / ".sweep-worktrees.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            stderr = self.sweep()
            self.assertIn("batch sweep already running", stderr)
        self.assertTrue((job / "wt").is_dir())

    def test_keeps_worktree_that_becomes_dirty_after_first_check_or_is_locked(self):
        dirty_url = "https://github.com/yesvus/ops/pull/485"
        locked_url = "https://github.com/yesvus/ops/pull/486"
        j_dirty = self.make_job("job-racy-dirty", issue=485, pr_url=dirty_url, days_ago=3.0)
        j_locked = self.make_job("job-locked-wt", issue=486, pr_url=locked_url, days_ago=3.0)
        self._git(self.checkout, "worktree", "lock", str(j_locked / "wt"))
        (j_locked / "pr-state").write_text("merged\n", encoding="utf-8")

        hook = self.root / "dirty-during-state-check.sh"
        hook.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "late edit\\n" >> "{j_dirty / "wt" / "README.md"}"\n'
            'echo merged\n',
            encoding="utf-8",
        )
        hook.chmod(0o755)

        stderr = self.sweep(KOVAN_PR_STATE_CMD=str(hook))
        self.assertIn("removed 0 worktrees", stderr)
        self.assertIn("kept job-racy-dirty: not clean at removal", stderr)
        self.assertIn("kept job-locked-wt: not clean at removal", stderr)
        self.assertTrue((j_dirty / "wt").is_dir())
        self.assertTrue((j_locked / "wt").is_dir())

    def test_keeps_job_with_later_fix_round_start_after_done(self):
        pr_url = "https://github.com/yesvus/ops/pull/490"
        job = self.make_job(
            "job-fix-started",
            issue=490,
            pr_url=pr_url,
            days_ago=3.0,
            extra_status=[
                f"{iso_days_ago(2.5)} job-fix-started fix1 start runner=codex model=m "
                "branch=day/490-job-fix-started timeout=60m kill_after=30s",
            ],
        )
        (job / "pr-state").write_text("merged\n", encoding="utf-8")
        stderr = self.sweep()
        self.assertIn("removed 0 worktrees", stderr)
        self.assertTrue((job / "wt").is_dir())


if __name__ == "__main__":
    unittest.main()
