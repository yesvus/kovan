"""Run the shell dispatch and fix entry points with local Git and a fake gh."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest

TOOLS = Path(__file__).resolve().parents[1] / "tools/kovan"
REPO = "yesvus/titiz"
URL = f"https://github.com/{REPO}.git"

GIT = """#!/usr/bin/env python3
import os, subprocess, sys

args = sys.argv[1:]
if "/workspace/titiz" in args:
    args[args.index("/workspace/titiz")] = os.environ["CHECKOUT"]
# The sandbox can itself live under /workspace; only that tree may reach real git.
sandbox = os.environ["SANDBOX"]
if any((arg == "/workspace" or arg.startswith("/workspace/")) and
       not (arg == sandbox or arg.startswith(sandbox + "/")) for arg in args):
    sys.exit(128)
if "push" in args:
    assert args[-2] == "https://github.com/yesvus/titiz.git", args
    args[-2] = os.environ["ORIGIN"]
if "fetch" in args:
    args = [os.environ["ORIGIN"] if a == "https://github.com/yesvus/titiz.git" else a for a in args]
git = os.environ["REAL_GIT"]
if args[-4:] == ["remote", "get-url", "--all", "origin"]:
    result = subprocess.run([git, *args], stdout=subprocess.PIPE)
    origin = os.fsencode(os.environ["ORIGIN"]) + b"\\n"
    for line in result.stdout.splitlines(keepends=True):
        sys.stdout.buffer.write(b"https://github.com/yesvus/titiz.git\\n" if line == origin else line)
    sys.exit(result.returncode)
os.execv(git, [git, *args])
"""

GH = """#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
with open(os.environ["GH_CALLS"], "a") as log:
    print(json.dumps(args), file=log)
if args[:2] == ["pr", "create"]:
    print("https://github.com/yesvus/titiz/pull/42")
elif args[:2] == ["api", "repos/yesvus/titiz/pulls?state=open&per_page=100&page=1"]:
    print("[]")
elif args[-1] == ".status.name // empty":
    print(os.environ["STATUS_ERROR"], file=sys.stderr)
    sys.exit(1)
elif args[:3] == ["api", "graphql", "--paginate"] and "projectItems" in " ".join(args):
    assert args[3:9] == ["-f", "owner=yesvus", "-f", "repo=titiz", "-F", "number=2309"], args
    assert args[-2] == "--jq" and ".project.number == 5" in args[-1], args
    if os.environ.get("BOARD_READ_ERROR"):
        print("gh: Not Found (HTTP 404)", file=sys.stderr)
        sys.exit(1)
    # The issue has no Project 5 item and falls back to native status at claim.
    pass
elif "pulls?state=open" in " ".join(args):
    print("42", "yesvus/titiz", os.environ["JOB_BRANCH"], os.environ["HEAD_SHA"], sep="\t")
elif args[-1].startswith("[.labels"):
    print("null" if 'index("in-progress")' in args[-1] else "area:agents")
"""

WORKER = """#!/usr/bin/env bash
set -eu
[[ ! -v GH_TOKEN && ! -v GITHUB_TOKEN && ! -v SSH_AUTH_SOCK ]]
[[ $GH_CONFIG_DIR == */nogh && $GIT_CONFIG_KEY_0 == credential.helper && -z $GIT_CONFIG_VALUE_0 ]]
touch "$WORKER_RAN"
if [[ ${NO_COMMIT:-0} == 0 ]]; then
  git -c user.name=Test -c user.email=test@example.invalid commit -qm 'test: exercise titiz' --allow-empty
fi
"""


class RepositoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.batch = self.root / "day-test"
        self.batch.mkdir()
        self.job = self.batch / "job1"
        self.checkout = self.root / "titiz"
        self.origin = self.root / "origin.git"
        for prompt in ("author.md", "review.md"):
            (self.batch / prompt).write_text("Work on {{ISSUE}} in {{BRANCH}}.")
        sweep_root = self.root / "sweep"
        sweep_root.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.calls = self.root / "gh-calls"
        self.calls.touch()
        self.worker = self.root / "worker-ran"
        self.env = dict(
            PATH=f"{self.bin}{os.pathsep}{os.defpath}", HOME=str(self.root),
            KOVAN_BATCH_DIR=str(self.batch), KOVAN_BATCH_DATE="20261129",
            KOVAN_SWEEP_ROOT=str(sweep_root), REAL_GIT=shutil.which("git"), GIT_CONFIG_NOSYSTEM="1",
            CHECKOUT=str(self.checkout), SANDBOX=str(self.root), ORIGIN=str(self.origin), GH_CALLS=str(self.calls),
            WORKER_RAN=str(self.worker), GH_TOKEN="fixture", GITHUB_TOKEN="fixture",
            SSH_AUTH_SOCK="fixture", STATUS_ERROR="gh: Issue is not on the project (HTTP 404)",
            JOB_BRANCH="day/2309-20261129",
        )
        for name, script in (("git", GIT), ("gh", GH), ("codex", WORKER)):
            path = self.bin / name
            path.write_text(script)
            path.chmod(0o755)
        self.git("init", "-q", "--bare", "-b", "master", str(self.origin))
        self.git("init", "-q", "-b", "master", str(self.checkout))
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "Base", "--allow-empty", cwd=self.checkout)
        self.git("remote", "add", "origin", str(self.origin), cwd=self.checkout)
        self.git("push", "-q", "origin", "master", cwd=self.checkout)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/master", cwd=self.checkout)
        self.git("remote", "set-url", "--push", "origin", URL, cwd=self.checkout)

    def git(self, *args, cwd=None):
        return subprocess.run([self.env["REAL_GIT"], *args], cwd=cwd or self.root,
                              env=self.env, check=True, capture_output=True, text=True).stdout.strip()

    def run_shell(self, script, *args, **kwargs):
        return subprocess.run([TOOLS / f"{script}.sh", *args], env=self.env, text=True,
                              capture_output=True, timeout=15, **kwargs)

    def bash(self, script):
        # Use the real git so the URL checks see the repository configuration.
        env = {**self.env, "PATH": f"{os.path.dirname(self.env['REAL_GIT'])}{os.pathsep}{os.defpath}"}
        return subprocess.run(["bash", "-c", script], env=env, text=True,
                              capture_output=True, timeout=15)

    def dispatch(self, repo=REPO):
        return self.run_shell("dispatch-job", "job1", "2309", "codex", "fixture",
                              "--repo", repo, input="Do the work.\n")

    def gh_calls(self):
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def await_job(self):
        result = self.dispatch()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        deadline = time.monotonic() + 10
        outcome = self.batch / "outcomes.jsonl"
        while time.monotonic() < deadline:
            if outcome.exists() and outcome.read_text().endswith("\n"):
                return json.loads(outcome.read_text().splitlines()[-1])
            time.sleep(0.05)
        self.fail((self.job / "status").read_text())

    def test_dispatch_and_fix_titiz_with_master_base(self):
        row = self.await_job()
        self.assertEqual((row["repo"], row["outcome"]), (REPO, "pr"), row)
        self.assertEqual((self.job / "repo").read_text(), REPO + "\n")
        self.assertTrue(self.worker.exists())
        self.assertIn(["api", f"repos/{REPO}/pulls?state=open&per_page=100&page=1"], self.gh_calls())
        self.assertIn(["pr", "create", "-R", REPO, "--base", "master"],
                      [call[:6] for call in self.gh_calls()])
        self.assertIn(["api", "-X", "POST", f"repos/{REPO}/issues/2309/labels", "-f", "labels[]=in-progress"],
                      self.gh_calls())
        self.assertFalse(any("PATCH" in call for call in self.gh_calls()))
        self.assertEqual(self.git("rev-parse", f'{self.env["JOB_BRANCH"]}^', cwd=self.origin),
                         self.git("rev-parse", "master", cwd=self.origin))

        (self.job / "fix1.md").write_text("Fix the PR.")
        self.env.update(NO_COMMIT="1", HEAD_SHA=row["head"])
        result = self.run_shell("run-fix", "job1", "fix1", "codex", "fixture", "--repo", REPO)
        self.assertIn("no-commit", (self.job / "status").read_text(), result.stderr)
        self.assertIn(["api", "-X", "POST", f"repos/{REPO}/issues/42/comments"],
                      [call[:4] for call in self.gh_calls()])
        (self.job / "fix2.md").write_text("Commit a follow-up.")
        self.env["NO_COMMIT"] = "0"
        result = self.run_shell("run-fix", "job1", "fix2", "codex", "fixture")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", f'{self.env["JOB_BRANCH"]}^', cwd=self.origin), row["head"])

        for saved in (None, "yesvus/unknown", "yesvus/kule", "yesvus/ops"):
            with self.subTest(saved=saved):
                metadata = self.job / "repo"
                if saved is None:
                    metadata.unlink()
                else:
                    metadata.write_text(saved + "\n")
                self.worker.unlink(missing_ok=True)
                result = self.run_shell("run-fix", "job1", "fix1", "codex", "fixture")
                self.assertNotEqual(result.returncode, 0, result)
                self.assertFalse(self.worker.exists())

    def _assert_selects_canonical_repo(self, name):
        result = self.bash(f"""
set -eu
export KOVAN_PUSH_URL=/tmp/some-mirror.git
source "{TOOLS / 'repository.sh'}"
kovan_select_repo yesvus/{name}
printf '%s\\n' "$checkout" "$repo_url" "$push_url"
""")
        self.assertEqual(result.returncode, 0, result.stderr)
        url = f"https://github.com/yesvus/{name}.git"
        self.assertEqual(result.stdout.splitlines(), [f"/workspace/{name}", url, url])

    def test_selects_active_product_repositories_with_canonical_urls(self):
        for name in ("yesvus-landing", "birtedcom", "personal", "leotron-yesvus"):
            with self.subTest(name=name):
                self._assert_selects_canonical_repo(name)

    def test_selects_kovan_repository_with_canonical_urls(self):
        self._assert_selects_canonical_repo("kovan")

    def test_refuses_before_github_access(self):
        for repo in ("yesvus/unknown", "yesvus/kule"):
            with self.subTest(repo=repo):
                result = self.dispatch(repo)
                self.assertNotEqual(result.returncode, 0, result)
                self.assertIn("not dispatched", result.stdout)
                if repo == "yesvus/unknown":
                    self.assertFalse(self.job.exists())
        self.git("remote", "set-url", "--push", "origin", "https://github.com/yesvus/ops.git",
                 cwd=self.checkout)
        result = self.dispatch()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("checkout missing or push URL mismatch", result.stdout)
        self.assertEqual(self.gh_calls(), [])

    def test_refuses_fetch_url_mismatch_before_github_access(self):
        self.git("remote", "set-url", "origin", "https://github.com/yesvus/ops.git",
                 cwd=self.checkout)
        result = self.dispatch()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("origin fetch URL mismatch", result.stdout)
        self.assertEqual(self.gh_calls(), [])

    def test_accepts_canonical_fetch_url_with_push_override(self):
        # The ops transport override changes only the push URL, so the fetch
        # URL keeps matching the selected repository.
        repo = self.root / "repo"
        self.git("init", "-q", "-b", "master", str(repo))
        script = f"""
set -eu
pgit() {{ git "$@"; }}
export KOVAN_PUSH_URL=/tmp/some-mirror.git
source {TOOLS / "repository.sh"}
kovan_select_repo yesvus/ops
kovan_check_fetch_url -C {repo}
"""
        self.git("remote", "add", "origin", "https://github.com/yesvus/ops.git", cwd=repo)
        self.assertEqual(self.bash(script).returncode, 0)
        self.git("remote", "set-url", "origin", URL, cwd=repo)
        self.assertNotEqual(self.bash(script).returncode, 0)
        self.git("remote", "set-url", "origin", "https://github.com/yesvus/ops.git", cwd=repo)
        self.git("config", "--add", "remote.origin.url", "https://github.com/yesvus/ops.git",
                 cwd=repo)
        self.assertNotEqual(self.bash(script).returncode, 0)

    def test_direct_run_refuses_unlisted_repo(self):
        self.job.mkdir()
        (self.job / "scope.md").write_text("Do the work.")
        result = self.run_shell("run-job", "job1", "2309", "codex", "fixture", "none", "none",
                                "--repo", "yesvus/unknown")
        self.assertNotEqual(result.returncode, 0, result)
        self.assertIn("repository is not allow-listed", (self.job / "status").read_text())
        self.assertEqual(self.gh_calls(), [])

    def test_direct_run_records_repo_when_scope_is_empty(self):
        self.job.mkdir()
        (self.job / "scope.md").write_text("")
        result = self.run_shell("run-job", "job1", "2309", "codex", "fixture", "none", "none",
                                "--repo", REPO)
        self.assertNotEqual(result.returncode, 0, result)
        row = json.loads((self.batch / "outcomes.jsonl").read_text().splitlines()[-1])
        self.assertEqual((row["outcome"], row["stage"], row["repo"]), ("failed", "setup", REPO))
        self.assertEqual(self.gh_calls(), [])

    def test_board_read_error_refuses_before_launch(self):
        self.env["BOARD_READ_ERROR"] = "1"
        result = self.dispatch()
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "not dispatched job1: issue status unavailable\n")
        self.assertFalse(self.job.exists())
        self.assertFalse(self.worker.exists())
        self.assertEqual([call[:3] for call in self.gh_calls()], [["api", "graphql", "--paginate"]])

    def test_other_native_status_error_still_refuses(self):
        self.env["STATUS_ERROR"] = "gh: Not Found (HTTP 404)"
        self.job.mkdir()
        (self.job / "scope.md").write_text("Do the work.")
        result = self.run_shell("run-job", "job1", "2309", "codex", "fixture", "none", "none",
                                "--repo", REPO)
        self.assertIn("SKIP issue status unavailable", (self.job / "status").read_text())
        self.assertFalse(self.worker.exists())
        self.assertFalse(any("-X" in call for call in self.gh_calls()))
