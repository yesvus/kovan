"""Worker-written git config must not redirect the Kovan push (#2170)."""
import json
import stat
import unittest
from unittest.mock import patch

import test_kovan_run_job as run_job_tests
from test_kovan_run_fix import KovanRunFixFixture, _git

CASES = ("cfg_url", "cfg_pushurl", "cfg_onbranch_include", "cfg_pushremote")

# Every redirect points at a path that is not a repository, so a push that
# followed it would fail instead of silently landing elsewhere.
WORKER_CONFIG = """
import os, subprocess
from pathlib import Path

GIT = os.environ.get("REAL_GIT", "git")

def git(*cmd):
    subprocess.run(
        [GIT, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *cmd],
        check=True, capture_output=True,
    )

def apply_worker_config(case, origin, decoy):
    branch = subprocess.run(
        [GIT, "rev-parse", "--abbrev-ref", "HEAD"], check=True, capture_output=True, text=True,
    ).stdout.strip()
    if case == "cfg_url":
        git("config", "remote.origin.url", decoy)
    elif case == "cfg_pushurl":
        git("config", "remote.origin.pushurl", decoy)
    elif case == "cfg_onbranch_include":
        include = Path(decoy + ".inc")
        include.write_text(
            f'[url "{decoy}"]\\n\\tinsteadOf = {origin}\\n\\tpushInsteadOf = {origin}\\n', encoding="utf-8",
        )
        git("config", "includeIf.onbranch:day/.path", str(include))
    elif case == "cfg_pushremote":
        git("remote", "add", "decoy", decoy)
        git("config", f"branch.{branch}.pushRemote", "decoy")
        git("config", "remote.pushDefault", "decoy")
"""

RUN_FIX_RUNNER = "#!/usr/bin/env python3\n" + WORKER_CONFIG + """
Path("work.txt").write_text("updated\\n", encoding="utf-8")
git("add", "work.txt")
git("commit", "-qm", "fix: worker change")
apply_worker_config(os.environ["FIX_CASE"], os.environ["TEST_ORIGIN"], os.environ["TEST_DECOY"])
"""


class KovanRunFixPushDestinationTest(KovanRunFixFixture):
    def _install_runner(self, source):
        stub = self.bin_dir / "codex"
        stub.write_text(source, encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IXUSR)

    def _run_case(self, case):
        self._install_runner(RUN_FIX_RUNNER)
        decoy = self.root / "decoy-not-a-repo"
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        before = self._origin_head()
        res = self._run(
            "job1", "fix1", "codex", "test-model", case=case,
            extra={"TEST_ORIGIN": str(self.origin), "TEST_DECOY": str(decoy)},
        )
        return res, before, decoy

    def _check_redirect_ignored(self, case):
        res, before, decoy = self._run_case(case)
        self.assertEqual(res.returncode, 0, (res.stderr, self._events()))
        self.assertFalse(decoy.exists())
        self.assertNotEqual(self._origin_head(), before)
        self.assertEqual(self._origin_head(), _git(self.wt, "rev-parse", "HEAD").stdout.strip())

    def test_worker_remote_url_cannot_redirect_push(self):
        self._check_redirect_ignored("cfg_url")

    def test_worker_pushurl_cannot_redirect_push(self):
        self._check_redirect_ignored("cfg_pushurl")

    def test_worker_onbranch_insteadof_cannot_redirect_push(self):
        self._check_redirect_ignored("cfg_onbranch_include")

    def test_worker_pushremote_cannot_redirect_push(self):
        self._check_redirect_ignored("cfg_pushremote")

    def test_normal_run_pushes_to_original_destination(self):
        res, before, _ = self._run_case("none")
        self.assertEqual(res.returncode, 0, (res.stderr, self._events()))
        self.assertNotEqual(self._origin_head(), before)

    def test_no_commit_ignores_fork_pr_with_same_branch(self):
        (self.job_dir / "fix1.md").write_text("Check only.\n", encoding="utf-8")
        head = {"ref": self.branch, "sha": self._origin_head()}
        prs = [[{"number": 5, "head": {**head, "repo": {"full_name": "fork/ops"}}}]]
        res = self._run(
            "job1", "fix1", "opencode", "test-model", case="no_commit",
            extra={"OPEN_PRS": json.dumps(prs)},
        )
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertEqual([c for c in self._gh_calls() if c[:3] == ["api", "-X", "POST"]], [])
        self.assertTrue(self._events()[-1].endswith("no unique open PR for the synced head"))

    def test_no_commit_ignores_pr_at_other_sha(self):
        (self.job_dir / "fix1.md").write_text("Check only.\n", encoding="utf-8")
        head = {"ref": self.branch, "sha": "0" * 40, "repo": {"full_name": "yesvus/ops"}}
        res = self._run(
            "job1", "fix1", "opencode", "test-model", case="no_commit",
            extra={"OPEN_PRS": json.dumps([[{"number": 6, "head": head}]])},
        )
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertEqual([c for c in self._gh_calls() if c[:3] == ["api", "-X", "POST"]], [])


def _job_stub():
    stub = run_job_tests.STUB
    old_rev_list = 'if command == "rev-list" and case not in {"redirect", "global_redirect"}:'
    old_codex = '    if case in {"redirect", "global_redirect", "helpers"}:\n'
    for old in (old_rev_list, old_codex):
        assert stub.count(old) == 1, old
    stub = stub.replace(
        old_rev_list,
        'if command == "rev-list" and case not in {"redirect", "global_redirect", *%r}:' % (CASES,),
    )
    new_codex = (
        "    if case in %r:\n"
        "        import subprocess\n"
        "        exec(%r)\n"
        "        git(\"commit\", \"-qm\", \"fix: worker change\", \"--allow-empty\")\n"
        "        apply_worker_config(case, os.environ[\"TEST_ORIGIN\"], os.environ[\"TEST_DECOY\"] + \"-missing\")\n"
    ) % (CASES, WORKER_CONFIG)
    return stub.replace(old_codex, new_codex + old_codex)


class KovanRunJobPushDestinationTest(unittest.TestCase):
    def _run_job(self, case):
        harness = run_job_tests.KovanRunJobTest()
        with patch.object(run_job_tests, "STUB", _job_stub()):
            return harness.run_job(case, pr_label_writes=run_job_tests.AREA_LABELS)

    def test_worker_config_cannot_redirect_push(self):
        for case in CASES:
            with self.subTest(case=case):
                result, row, _, _, _ = self._run_job(case)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": run_job_tests.PR})

    def test_normal_run_pushes_to_original_destination(self):
        result, row, _, _, _ = self._run_job("success")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": run_job_tests.PR})


if __name__ == "__main__":
    unittest.main()
