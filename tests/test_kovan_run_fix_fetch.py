"""Exercise dispatcher fetch setup and fetch failures in tools/kovan/run-fix.sh."""

import shutil

if __package__:
    from .test_kovan_run_fix import KovanRunFixFixture, _git
else:
    from test_kovan_run_fix import KovanRunFixFixture, _git


class KovanRunFixFetchTest(KovanRunFixFixture):
    def test_snapshots_https_helpers_without_logging_them(self):
        url = "https://push.example.invalid/ops.git"
        key = "credential.https://push.example.invalid.helper"
        old_helper = self.bin_dir / "fake-credential-old"
        old_helper.write_text("#!/bin/sh\nprintf 'username=old\\npassword=old\\n'\n")
        old_helper.chmod(0o755)
        helper = self.bin_dir / "fake-credential-current"
        helper.write_text("#!/bin/sh\nprintf 'username=test\\npassword=fake\\n'\n")
        helper.chmod(0o755)
        _git(self.main_repo, "config", "remote.origin.pushurl", url)
        _git(self.main_repo, "remote", "set-url", "origin", url)
        _git(self.root, "config", "--global", "--add", key, str(old_helper))
        _git(self.root, "config", "--global", "--add", key, "")
        _git(self.root, "config", "--global", "--add", key, str(helper))
        real_git = shutil.which("git")
        stub = self.bin_dir / "git"
        stub.write_text("""#!/usr/bin/env python3
import os
import subprocess
import sys

args = sys.argv[1:]
git = os.environ["REAL_GIT"]
if "fetch" in args or "--symref" in args:
    assert os.environ["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert "protocol.ext.allow=never" in args
    args = [os.environ["TEST_ORIGIN"] if a == os.environ["KOVAN_PUSH_URL"] else a for a in args]
if "push" in args:
    assert os.environ["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert args[-2] == os.environ["KOVAN_PUSH_URL"]
    result = subprocess.run(
        [git, *args[:args.index("push")], "credential", "fill"],
        input=f"url={args[-2]}\\n\\n", capture_output=True, text=True, check=True,
    )
    assert "password=fake" in result.stdout
    assert "password=old" not in result.stdout
else:
    os.execv(git, [git, *args])
""")
        stub.chmod(0o755)
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        res = self._run("job1", "fix1", "codex", "test-model", case="helpers",
                        extra={"KOVAN_PUSH_URL": url, "REAL_GIT": real_git,
                               "TEST_ORIGIN": str(self.origin)})
        self.assertEqual(res.returncode, 0, self._events())
        for name in (old_helper, helper):
            for path in (*self.batch.rglob("*.log"), self.job_dir / "status"):
                self.assertNotIn(name.name, path.read_text())
            self.assertNotIn(name.name, res.stdout + res.stderr)

    def test_resolves_remote_master_without_local_origin_head(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        _git(self.origin, "branch", "-m", "main", "master")
        self.assertNotEqual(
            _git(self.wt, "symbolic-ref", "refs/remotes/origin/HEAD", check=False).returncode, 0,
        )
        res = self._run("job1", "fix1", "codex", "test-model")
        self.assertEqual(res.returncode, 0, self._events())
        events = "\n".join(self._events())
        self.assertIn("fetched base=master", events)
        self.assertNotIn("FAIL sync", events)

    def test_prefers_recorded_pr_base_to_origin_head(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        _git(self.origin, "branch", "stack/parent", "main")
        _git(self.wt, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        base_sha = _git(self.origin, "rev-parse", "stack/parent").stdout.strip()
        (self.job_dir / "status").write_text(
            f"2026-11-27T00:00:00Z job1 #1 fetched base=stack/parent base_sha={base_sha}\n"
            "2026-11-27T00:00:00Z job1 #1 DONE pr=https://github.com/yesvus/ops/pull/7\n",
            encoding="utf-8",
        )
        res = self._run("job1", "fix1", "codex", "test-model")
        self.assertEqual(res.returncode, 0, self._events())
        self.assertIn(f"fetched base=stack/parent base_sha={base_sha}", "\n".join(self._events()))

    def test_falls_back_to_remote_head_when_recorded_base_is_gone(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        _git(self.origin, "branch", "stack/parent", "main")
        parent_sha = _git(self.origin, "rev-parse", "stack/parent").stdout.strip()
        main_sha = _git(self.origin, "rev-parse", "main").stdout.strip()
        _git(self.origin, "update-ref", "-d", "refs/heads/stack/parent")
        (self.job_dir / "status").write_text(
            f"2026-11-27T00:00:00Z job1 #1 fetched base=stack/parent base_sha={parent_sha}\n"
            "2026-11-27T00:00:00Z job1 #1 DONE pr=https://github.com/yesvus/ops/pull/7\n",
            encoding="utf-8",
        )
        res = self._run("job1", "fix1", "codex", "test-model")
        self.assertEqual(res.returncode, 0, self._events())
        events = "\n".join(self._events())
        self.assertIn("WARN recorded base stack/parent gone on origin; using remote HEAD", events)
        self.assertIn(f"fetched base=main base_sha={main_sha}", events)
        self.assertNotIn("FAIL sync", events)

    def test_gone_recorded_base_ignores_cached_origin_head(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        _git(self.origin, "branch", "stack/parent", "main")
        parent_sha = _git(self.origin, "rev-parse", "stack/parent").stdout.strip()
        main_sha = _git(self.origin, "rev-parse", "main").stdout.strip()
        _git(self.wt, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/stack/parent")
        _git(self.origin, "update-ref", "-d", "refs/heads/stack/parent")
        (self.job_dir / "status").write_text(
            f"2026-11-27T00:00:00Z job1 #1 fetched base=stack/parent base_sha={parent_sha}\n"
            "2026-11-27T00:00:00Z job1 #1 DONE pr=https://github.com/yesvus/ops/pull/7\n",
            encoding="utf-8",
        )
        res = self._run("job1", "fix1", "codex", "test-model")
        self.assertEqual(res.returncode, 0, self._events())
        events = "\n".join(self._events())
        self.assertIn("WARN recorded base stack/parent gone on origin; using remote HEAD", events)
        self.assertIn(f"fetched base=main base_sha={main_sha}", events)
        self.assertNotIn("fetched base=stack/parent", events)
        self.assertNotIn("FAIL sync", events)

    def test_recorded_base_check_error_does_not_fall_back(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        _git(self.origin, "branch", "stack/parent", "main")
        parent_sha = _git(self.origin, "rev-parse", "stack/parent").stdout.strip()
        _git(self.origin, "update-ref", "-d", "refs/heads/stack/parent")
        (self.job_dir / "status").write_text(
            f"2026-11-27T00:00:00Z job1 #1 fetched base=stack/parent base_sha={parent_sha}\n"
            "2026-11-27T00:00:00Z job1 #1 DONE pr=https://github.com/yesvus/ops/pull/7\n",
            encoding="utf-8",
        )
        real_git = shutil.which("git")
        stub = self.bin_dir / "git"
        stub.write_text("""#!/usr/bin/env python3
import os
import sys

args = sys.argv[1:]
if "ls-remote" in args and "--exit-code" in args:
    sys.stderr.write("fatal: simulated transport error\\n")
    sys.exit(128)
os.execv(os.environ["REAL_GIT"], [os.environ["REAL_GIT"], *args])
""", encoding="utf-8")
        stub.chmod(0o755)
        res = self._run("job1", "fix1", "codex", "test-model", extra={"REAL_GIT": real_git})
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._calls(), [])
        events = "\n".join(self._events())
        self.assertNotIn("WARN recorded base", events)
        self.assertIn("FAIL sync rc=128", events)

    def test_warns_and_fetches_only_head_when_base_is_unresolved(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        _git(self.origin, "symbolic-ref", "HEAD", "refs/heads/missing")
        _git(self.origin, "update-ref", "-d", "refs/heads/main")
        res = self._run("job1", "fix1", "codex", "test-model")
        self.assertEqual(res.returncode, 0, self._events())
        events = "\n".join(self._events())
        self.assertIn("WARN base branch unresolved; skipping base fetch", events)
        self.assertIn(f"fetched head={self.branch}", events)
        self.assertIn("already fetched the PR head", self._calls()[0][-1])

    def test_fetch_failure_propagates_nonzero_status(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        _git(self.origin, "update-ref", "-d", f"refs/heads/{self.branch}")
        res = self._run("job1", "fix1", "codex", "test-model")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._calls(), [])
        failures = [line for line in self._events() if " job1 fix1 FAIL sync rc=" in line]
        self.assertTrue(failures, self._events())
        self.assertNotEqual(int(failures[-1].rsplit("rc=", 1)[1]), 0)

    def _install_checkout_git_wrapper(self, *, drop_origin_head_after_checkout_read=False):
        real_git = shutil.which("git")
        stub = self.bin_dir / "git"
        drop_flag = "True" if drop_origin_head_after_checkout_read else "False"
        stub.write_text(f"""#!/usr/bin/env python3
import os
import subprocess
import sys

args = sys.argv[1:]
git = os.environ["REAL_GIT"]
main_repo = os.environ["TEST_MAIN_REPO"]
used_checkout = "/workspace/ops" in args
args = [main_repo if a == "/workspace/ops" else a for a in args]
if {drop_flag} and used_checkout and "symbolic-ref" in args and "refs/remotes/origin/HEAD" in args:
    res = subprocess.run([git, *args])
    subprocess.run([git, "-C", main_repo, "symbolic-ref", "-d", "refs/remotes/origin/HEAD"], check=False)
    sys.exit(res.returncode)
os.execv(git, [git, *args])
""", encoding="utf-8")
        stub.chmod(0o755)
        return real_git

    def test_unreadable_origin_head_with_repo_file_fails_mismatch(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        (self.job_dir / "repo").write_text("yesvus/ops\n", encoding="utf-8")
        self.assertNotEqual(
            _git(self.main_repo, "symbolic-ref", "refs/remotes/origin/HEAD", check=False).returncode, 0,
        )
        real_git = self._install_checkout_git_wrapper()
        res = self._run("job1", "fix1", "codex", "test-model",
                        extra={"REAL_GIT": real_git, "TEST_MAIN_REPO": str(self.main_repo)})
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._calls(), [])
        events = self._events()
        self.assertTrue(
            any(" job1 fix1 FAIL repository checkout or branch mismatch" in line for line in events),
            events,
        )

    def test_unresolvable_base_with_repo_file_fails_sync_before_worker(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        (self.job_dir / "repo").write_text("yesvus/ops\n", encoding="utf-8")
        _git(self.main_repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        _git(self.origin, "symbolic-ref", "HEAD", "refs/heads/missing")
        _git(self.origin, "update-ref", "-d", "refs/heads/main")
        real_git = self._install_checkout_git_wrapper(drop_origin_head_after_checkout_read=True)
        res = self._run("job1", "fix1", "codex", "test-model",
                        extra={"REAL_GIT": real_git, "TEST_MAIN_REPO": str(self.main_repo)})
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._calls(), [])
        events = self._events()
        self.assertTrue(any(" job1 fix1 FAIL sync rc=1" in line for line in events), events)
        self.assertFalse(any("WARN base branch unresolved" in line for line in events), events)
