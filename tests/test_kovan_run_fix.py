"""Exercise tools/kovan/run-fix.sh without GitHub or network access."""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "tools/kovan/run-fix.sh"

FAKE_RUNNER = """#!/usr/bin/env python3
import fcntl, json, os, signal, subprocess, sys, time
from pathlib import Path

tool, args, case = Path(sys.argv[0]).name, sys.argv[1:], os.environ["FIX_CASE"]
with open(os.environ["CALLS"], "a", encoding="utf-8") as stream:
    print(json.dumps([tool, *args]), file=stream)

for var in (
    "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
    "SSH_AUTH_SOCK", "GIT_CONFIG_PARAMETERS", "GIT_ASKPASS", "SSH_ASKPASS", "DOCKER_AUTH_CONFIG",
):
    assert var not in os.environ, f"credential env leaked: {var}"
assert Path(os.environ["GH_CONFIG_DIR"]).name == "nogh"
assert os.environ["GIT_TERMINAL_PROMPT"] == "0"
assert os.environ["GIT_SSH_COMMAND"] == "false"
assert (os.environ["GIT_CONFIG_COUNT"], os.environ["GIT_CONFIG_KEY_0"], os.environ["GIT_CONFIG_VALUE_0"]) == (
    "1", "credential.helper", "",
)
try:
    fcntl.fcntl(9, fcntl.F_GETFD)
except OSError:
    pass
else:
    raise AssertionError("lock fd 9 leaked into worker")

pid_path = Path(os.environ["JOB_DIR"]) / f'{os.environ["FIX_NAME"]}.pid'
assert int(pid_path.read_text(encoding="utf-8").strip()) == os.getppid()
scratch = Path(os.environ["TMPDIR"])
assert os.environ["TMP"] == os.environ["TEMP"] == str(scratch) and scratch.parent == pid_path.parent and scratch.stat().st_mode & 0o777 == 0o700
(scratch / "worker-file").write_text("temporary")
def emit(text):
    if tool == "codex":
        Path(args[args.index("-o") + 1]).write_text(text, encoding="utf-8")
    else:
        print(text, end="")

def git(*cmd):
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *cmd],
        check=True, capture_output=True, text=True,
    )

if case in {"success", "redirect", "global_redirect", "helpers", "rewrite_repo"}:
    Path("work.txt").write_text(f"updated by {tool}\\n", encoding="utf-8")
    git("add", "work.txt")
    git("commit", "-qm", f"fix: apply {tool} change")
    if case == "rewrite_repo":
        (pid_path.parent / "repo").write_text("yesvus/titiz\\n")
    if case == "redirect":
        origin, decoy = os.environ["TEST_ORIGIN"], os.environ["TEST_DECOY"]
        git("config", "extensions.worktreeConfig", "true")
        git("config", "--worktree", "remote.origin.url", decoy)
        git("config", "--worktree", "remote.origin.pushurl", decoy)
        git("config", f"url.{decoy}.insteadOf", origin)
        git("config", f"url.{decoy}.pushInsteadOf", origin)
    if case == "global_redirect":
        origin, decoy = os.environ["TEST_ORIGIN"], os.environ["TEST_DECOY"]
        git("config", "--global", f"url.{decoy}.insteadOf", origin)
        git("config", "--global", f"url.{decoy}.pushInsteadOf", origin)
    if case == "helpers":
        git("config", "--global", "--replace-all", "credential.https://push.example.invalid.helper", "false")
    emit("Applied fix cleanly.\\nEnvironment:\\nENV_LINE=hidden\\n\\nghp_fakevalue\\nPRIVATE_VAR=hide-me\\nDone.\\n")
elif case == "no_commit":
    emit("Nothing to change.\\nSLACK_WEBHOOK: https://hooks.example.invalid/services/T00/B00/XXXX\\n")
elif case == "hook":
    Path("work.txt").write_text(f"updated by {tool}\\n", encoding="utf-8")
    git("add", "work.txt")
    git("commit", "-qm", f"fix: apply {tool} change")
    common = Path(subprocess.run(
        ["git", "rev-parse", "--git-common-dir"],
        check=True, capture_output=True, text=True,
    ).stdout.strip())
    if not common.is_absolute():
        common = Path.cwd() / common
    hook_dir = common / "hooks"
    marker = os.environ["HOOK_MARKER"]
    for hook_name in ("pre-push", "reference-transaction"):
        hook = hook_dir / hook_name
        hook.write_text(f"#!/bin/sh\\necho {hook_name} >> '{marker}'\\nexit 1\\n", encoding="utf-8")
        hook.chmod(0o755)
    emit("Applied fix cleanly.\\n")
elif case == "fail_with_commit":
    Path("work.txt").write_text("bad change\\n", encoding="utf-8")
    git("add", "work.txt")
    git("commit", "-qm", "fix: partial")
    print("Runner failed with error", file=sys.stderr)
    sys.exit(17)
elif case == "fail_dirty":
    Path("work.txt").write_text("partial worker change\\n", encoding="utf-8")
    print("Runner failed with dirty worktree", file=sys.stderr)
    sys.exit(17)
elif case == "dirty_after":
    Path("work.txt").write_text("committed\\n", encoding="utf-8")
    git("add", "work.txt")
    git("commit", "-qm", "fix: commit")
    Path("work.txt").write_text("uncommitted\\n", encoding="utf-8")
    git("add", "work.txt")
    Path("leftover.tmp").write_text("untracked\\n", encoding="utf-8")
    Path("new binary.bin").write_bytes(bytes(range(256)))
    emit("Left a temp file behind.\\n")
elif case == "rewrite_history":
    git("commit", "--amend", "-qm", "rewritten base")
    emit("Rewrote base commit.\\n")
elif case == "branch_changed":
    git("checkout", "-qb", "other-branch")
    Path("work.txt").write_text("wrong branch\\n", encoding="utf-8")
    git("add", "work.txt")
    git("commit", "-qm", "fix: wrong branch")
elif case == "queue":
    tag = args[-1].splitlines()[0]
    order_log = Path(os.environ["ORDER_LOG"])
    with open(order_log, "a", encoding="utf-8") as stream:
        stream.write(f"{tag}:start\\n")
    Path(f"{tag}.txt").write_text(f"{tag}\\n", encoding="utf-8")
    if tag == "fix1":
        Path(os.environ["STARTED_FLAG"]).write_text("1", encoding="utf-8")
        gate, deadline = Path(os.environ["RELEASE_GATE"]), time.monotonic() + 10.0
        while not gate.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert gate.exists(), "timed out waiting for release gate"
    git("add", f"{tag}.txt")
    git("commit", "-qm", f"fix: {tag}")
    with open(order_log, "a", encoding="utf-8") as stream:
        stream.write(f"{tag}:done\\n")
    emit(f"Completed {tag}.\\n")
elif case == "ignore_term":
    signal.signal(signal.SIGTERM, lambda *_: None)
    Path(os.environ["RUNNER_PID_FILE"]).write_text(str(os.getpid()), encoding="utf-8")
    Path(os.environ["STARTED_FLAG"]).write_text("1", encoding="utf-8")
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        time.sleep(0.05)
    sys.exit(0)
"""

FAKE_GH = """#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
record = os.environ.get("GH_CALLS")
if record:
    with open(record, "a", encoding="utf-8") as stream:
        print(json.dumps(args), file=stream)
case = os.environ.get("GH_CASE", "ok")
if args[:2] == ["pr", "list"]:
    print(json.loads(os.environ["OPEN_PRS"])[0][0]["number"])
    sys.exit(0)
if args[:3] == ["api", "--paginate", "repos/yesvus/ops/pulls?state=open&per_page=100"]:
    assert args[3:] == ["--jq", '.[] | [.number, (.head.repo.full_name // "-"), .head.ref, .head.sha] | @tsv']
    for page in json.loads(os.environ["OPEN_PRS"]):
        for pr in page:
            head = pr["head"]
            print(pr["number"], head["repo"]["full_name"], head["ref"], head["sha"], sep="\t")
    sys.exit(0)
if args[:2] == ["api", "-X"]:
    sys.exit(1 if case == "api_fail" else 0)
sys.exit(0)
"""

def _git(cwd, *args, check=True):
    return subprocess.run(["git", "-C", str(cwd), *args], check=check, capture_output=True, text=True)

class KovanRunFixFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.system_config = self.root / "gitconfig-system"
        self.system_config.write_text("", encoding="utf-8")
        git_env = patch.dict(os.environ, {"HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1"})
        git_env.start()
        self.addCleanup(git_env.stop)
        self.batch = self.root / "day-20261127"
        self.batch.mkdir()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.calls_file = self.root / "calls"
        for tool in ("codex", "agy", "opencode"):
            stub = self.bin_dir / tool
            stub.write_text(FAKE_RUNNER, encoding="utf-8")
            stub.chmod(0o755)
        self.gh_calls_file = self.root / "gh_calls"
        gh_stub = self.bin_dir / "gh"
        gh_stub.write_text(FAKE_GH, encoding="utf-8")
        gh_stub.chmod(0o755)
        self.origin = self.root / "origin.git"
        self.origin.mkdir()
        _git(self.origin, "init", "-q", "--bare", "-b", "main")
        self.main_repo = self.root / "ops"
        self.main_repo.mkdir()
        _git(self.main_repo, "init", "-q", "-b", "main")
        _git(self.main_repo, "remote", "add", "origin", str(self.origin))
        (self.main_repo / "work.txt").write_text("base\n", encoding="utf-8")
        _git(self.main_repo, "add", "work.txt")
        _git(self.main_repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
        _git(self.main_repo, "push", "-q", "-u", "origin", "main")
        self.branch = "day/2056-20261127"
        self.job_dir = self.batch / "job1"
        self.job_dir.mkdir()
        self.wt = self.job_dir / "wt"
        _git(self.main_repo, "branch", self.branch, "main")
        _git(self.main_repo, "worktree", "add", "-q", str(self.wt), self.branch)
        _git(self.wt, "push", "-q", "-u", "origin", self.branch)

    def _env(self, case, *, fix_name="fix1", installed=False, extra=None):
        head = {
            "ref": self.branch,
            "sha": _git(self.origin, "rev-parse", "--verify", f"refs/heads/{self.branch}", check=False).stdout.strip(),
            "repo": {"full_name": "yesvus/ops"},
        }
        env = {
            "OPEN_PRS": json.dumps([
                [
                    {"number": 5, "head": {**head, "repo": {"full_name": "fork/ops"}}},
                    {"number": 6, "head": {**head, "sha": "0" * 40}},
                ],
                [{"number": 7, "head": head}],
            ]),
            "PATH": f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": str(self.system_config),
            "KOVAN_PUSH_URL": str(self.origin),
            "CALLS": str(self.calls_file),
            "GH_CALLS": str(self.gh_calls_file),
            "FIX_CASE": case,
            "JOB_DIR": str(self.job_dir),
            "FIX_NAME": fix_name,
            **dict.fromkeys(
                ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                 "SSH_AUTH_SOCK", "GIT_ASKPASS", "SSH_ASKPASS", "DOCKER_AUTH_CONFIG"),
                "fake-secret",
            ),
            "GIT_CONFIG_PARAMETERS": "'credential.helper=fake'",
        }
        # setup-python interpreters need LD_LIBRARY_PATH to load libpython.
        if "LD_LIBRARY_PATH" in os.environ:
            env["LD_LIBRARY_PATH"] = os.environ["LD_LIBRARY_PATH"]
        if not installed:
            env["KOVAN_BATCH_DIR"] = str(self.batch)
        if extra:
            env.update(extra)
        return env

    def _run(self, *args, case="success", fix_name="fix1", installed=False, extra=None):
        if installed:
            for name in ("repository.sh", "accounting.sh"):
                shutil.copy2(SCRIPT.with_name(name), self.batch)
        script = Path(shutil.copy2(SCRIPT, self.batch / "run-fix.sh")) if installed else SCRIPT
        return subprocess.run(
            [str(script), *args], cwd=self.root,
            env=self._env(case, fix_name=fix_name, installed=installed, extra=extra),
            capture_output=True, text=True, timeout=15,
        )

    def _events(self):
        path = self.batch / "events.log"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def _calls(self):
        if not self.calls_file.exists():
            return []
        return [json.loads(line) for line in self.calls_file.read_text(encoding="utf-8").splitlines()]

    def _gh_calls(self):
        if not self.gh_calls_file.exists():
            return []
        return [json.loads(line) for line in self.gh_calls_file.read_text(encoding="utf-8").splitlines()]

    def _origin_head(self):
        return _git(self.origin, "rev-parse", f"refs/heads/{self.branch}").stdout.strip()


class KovanRunFixTest(KovanRunFixFixture):
    def test_argument_validation(self):
        bad = [
            (), ("job1", "fix1", "codex"), ("job1", "fix1", "codex", "m", "extra"),
            ("../bad", "fix1", "codex", "m"), ("BadId", "fix1", "codex", "m"),
            ("-job1", "fix1", "codex", "m"), ("a" * 32, "fix1", "codex", "m"),
            ("job1", "../fix1", "codex", "m"), ("job1", "fix.1", "codex", "m"),
            ("job1", "a" * 32, "codex", "m"), ("job1", "fix1", "unknown-runner", "m"),
            ("job1", "fix1", "codex", ""), ("job1", "fix1", "codex", "bad model"),
            ("job1", "fix1", "codex", "--evil"),
        ]
        for args in bad:
            with self.subTest(args=args):
                self.assertEqual(self._run(*args).returncode, 2)
        bad_kill_after = self._run("job1", "fix1", "codex", "m", extra={"KOVAN_FIX_KILL_AFTER": "1m"})
        self.assertEqual(bad_kill_after.returncode, 2)
        self.assertIn("Invalid KOVAN_FIX_KILL_AFTER", bad_kill_after.stderr)
        self.assertEqual(self._events(), [])
        self.assertEqual(self._calls(), [])

    def test_zero_timeout_is_rejected(self):
        before = self._origin_head()
        for value in ("0", "0s", "00m"):
            with self.subTest(value=value):
                res = self._run("job1", "fix1", "codex", "m", extra={"KOVAN_FIX_TIMEOUT": value})
                self.assertEqual(res.returncode, 2)
                self.assertIn("Invalid KOVAN_FIX_TIMEOUT", res.stderr)
                self.assertEqual(self._origin_head(), before)

    def test_preflight_refusals(self):
        self.assertNotEqual(self._run("job1", "fix1", "codex", "m").returncode, 0)
        self.assertTrue(any("job1 fix1 FAIL missing-spec" in line for line in self._events()))

        missing_job = self.batch / "job2"
        missing_job.mkdir()
        (missing_job / "fix1.md").write_text("do work\n", encoding="utf-8")
        self.assertNotEqual(self._run("job2", "fix1", "codex", "m").returncode, 0)
        self.assertTrue(any("job2 fix1 FAIL missing-worktree" in line for line in self._events()))

        # Untracked file must be refused even when status.showUntrackedFiles=no
        (self.job_dir / "fix1.md").write_text("do work\n", encoding="utf-8")
        _git(self.wt, "config", "status.showUntrackedFiles", "no")
        (self.wt / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        self.assertNotEqual(self._run("job1", "fix1", "codex", "m").returncode, 0)
        self.assertTrue(any("job1 fix1 FAIL dirty-worktree" in line for line in self._events()))
        (self.wt / "untracked.txt").unlink()
        _git(self.wt, "config", "--unset", "status.showUntrackedFiles")

        (self.wt / "work.txt").write_text("modified\n", encoding="utf-8")
        self.assertNotEqual(self._run("job1", "fix1", "codex", "m").returncode, 0)
        _git(self.wt, "checkout", "--", "work.txt")

        _git(self.wt, "checkout", "-q", "--detach", "HEAD")
        self.assertNotEqual(self._run("job1", "fix1", "codex", "m").returncode, 0)
        self.assertTrue(any("job1 fix1 FAIL detached-head" in line for line in self._events()))
        self.assertEqual(self._calls(), [])

    def test_success_all_runners_and_redaction(self):
        cases = (
            ("codex", "gpt-6.2-sol", True),
            ("agy", "gemini-4-neon-high", False),
            ("opencode", "opencode-go/deepseek-v4.1-flash", False),
        )
        for idx, (runner, model, installed) in enumerate(cases, start=1):
            name = f"fix{idx}"
            (self.job_dir / f"{name}.md").write_text(f"Fix prompt {idx}\n", encoding="utf-8")
            before = self._origin_head()
            with self.subTest(runner=runner):
                res = self._run("job1", name, runner, model, case="success", fix_name=name, installed=installed)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertNotEqual(self._origin_head(), before)
                self.assertFalse((self.job_dir / f"{name}.pid").exists() or list(self.job_dir.glob(f"{name}.tmp.*")))
                summary = (self.job_dir / f"{name}.summary").read_text(encoding="utf-8")
                self.assertEqual(summary, "Applied fix cleanly.\nDone.\n")
                events = [line for line in self._events() if f" job1 {name} " in line]
                self.assertTrue(any(f" job1 {name} start " in line for line in events), events)
                self.assertTrue(any(f" job1 {name} end rc=0" in line for line in events), events)
                self.assertTrue(any(f" job1 {name} pushed commits=1" in line for line in events), events)
        calls = self._calls()
        paragraph = ("Finish by committing all changes in one commit with an imperative message. "
                     "The worktree must be clean when you finish.")
        self.assertEqual(calls[0][:6], ["codex", "exec", "-m", "gpt-6.2-sol", "--dangerously-bypass-approvals-and-sandbox", "-C"])
        self.assertEqual(calls[0][-1], f"Fix prompt 1\n\n{paragraph}")
        self.assertEqual(calls[1][:5], ["agy", "-p", f"Fix prompt 2\n\n{paragraph}", "--model", "gemini-4-neon-high"])
        self.assertIn("--dangerously-skip-permissions", calls[1])
        self.assertEqual(calls[2], ["opencode", "run", "--auto", "-m", "opencode-go/deepseek-v4.1-flash", f"Fix prompt 3\n\n{paragraph}"])

    def test_parent_git_ignores_worker_hooks(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        marker = self.root / "hook.marker"
        before = self._origin_head()
        res = self._run(
            "job1", "fix1", "codex", "test-model",
            case="hook", extra={"HOOK_MARKER": str(marker)},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotEqual(self._origin_head(), before)
        if marker.exists():
            self.assertEqual(marker.read_text(encoding="utf-8"), "")

    def test_push_ignores_worker_remote_config(self):
        self._check_worker_redirect("redirect")

    def test_push_ignores_worker_global_config(self):
        self._check_worker_redirect("global_redirect")

    def _check_worker_redirect(self, case):
        decoy = self.root / "decoy.git"
        decoy.mkdir()
        _git(decoy, "init", "-q", "--bare")
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        before = self._origin_head()
        res = self._run(
            "job1", "fix1", "codex", "test-model", case=case,
            extra={"TEST_ORIGIN": str(self.origin), "TEST_DECOY": str(decoy)},
        )
        self.assertEqual(res.returncode, 0, self._events())
        self.assertEqual(_git(decoy, "for-each-ref").stdout, "")
        self.assertNotEqual(self._origin_head(), before)
        self.assertEqual(self._origin_head(), _git(self.wt, "rev-parse", "HEAD").stdout.strip())

    def test_refuses_poisoned_push_url(self):
        self._check_unexpected_push_urls("poisoned")

    def test_refuses_multiple_push_urls(self):
        self._check_unexpected_push_urls("multiple")

    def test_refuses_mismatched_push_url(self):
        self._check_unexpected_push_urls("mismatch")

    def _check_unexpected_push_urls(self, case):
        decoy = self.root / "decoy.git"
        _git(self.root, "init", "-q", "--bare", str(decoy))
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        before = _git(self.origin, "for-each-ref").stdout
        if case == "poisoned":
            _git(self.main_repo, "config", f"url.{decoy}.pushInsteadOf", str(self.origin))
        elif case == "multiple":
            for bare in (self.origin, decoy):
                _git(self.main_repo, "config", "--add", "remote.origin.pushurl", str(bare))
        else:
            _git(self.main_repo, "remote", "set-url", "origin", str(decoy))
        res = self._run("job1", "fix1", "codex", "test-model")
        self.assertNotEqual(res.returncode, 0)
        self.assertTrue(self._events()[-1].endswith("FAIL push-setup rc=1"), self._events())
        self.assertEqual(self._calls(), [])
        self.assertEqual(_git(self.origin, "for-each-ref").stdout, before)
        self.assertEqual(_git(decoy, "for-each-ref").stdout, "")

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
                        extra={"KOVAN_PUSH_URL": url, "REAL_GIT": real_git})
        self.assertEqual(res.returncode, 0, self._events())
        for name in (old_helper, helper):
            for path in (*self.batch.rglob("*.log"), self.job_dir / "status"):
                self.assertNotIn(name.name, path.read_text())
            self.assertNotIn(name.name, res.stdout + res.stderr)

    def test_refuses_generic_global_credential_helper(self):
        url = "https://push.example.invalid/ops.git"
        _git(self.main_repo, "config", "remote.origin.pushurl", url)
        _git(self.root, "config", "--global", "--add", "credential.helper", "store")
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        before = self._origin_head()
        res = self._run("job1", "fix1", "codex", "test-model", extra={"KOVAN_PUSH_URL": url})
        self.assertNotEqual(res.returncode, 0)
        self.assertTrue(self._events()[-1].endswith("FAIL push-setup rc=1"), self._events())
        self.assertEqual(self._calls(), [])
        self.assertEqual(self._origin_head(), before)
        self.assertIn("generic global credential.helper is not supported", (self.job_dir / "fix1.log").read_text())

    def test_script_runs_no_bare_parent_git(self):
        pattern = re.compile(r"^\s*git |[;&|(] *git -C")
        offenders = [
            line for line in SCRIPT.read_text(encoding="utf-8").splitlines()
            if pattern.search(line) and not line.strip().startswith("pgit() {")
        ]
        self.assertEqual(offenders, [])

    def test_no_commit_report_calls_are_bounded(self):
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("timeout 60 gh api --paginate", text)
        self.assertIn("timeout 60 gh api -X POST", text)
        pattern = re.compile(r"(^|[^0-9] )gh (pr|api) ")
        offenders = [
            line for line in text.splitlines()
            if pattern.search(line) and "timeout 60 gh" not in line
        ]
        self.assertEqual(offenders, [])

    def test_no_commit_exits_nonzero_and_logs(self):
        (self.job_dir / "fix1.md").write_text("Check only\n", encoding="utf-8")
        before = self._origin_head()
        res = self._run("job1", "fix1", "opencode", "test-model", case="no_commit")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._origin_head(), before)
        self.assertEqual(
            (self.job_dir / "fix1.summary").read_text(encoding="utf-8"),
            "Nothing to change.\nSLACK_WEBHOOK: https://hooks.example.invalid/services/T00/B00/XXXX\n",
        )
        events = self._events()
        self.assertTrue(any(" job1 fix1 start " in line for line in events), events)
        self.assertTrue(any(" job1 fix1 end rc=0" in line for line in events), events)
        self.assertTrue(any(line.endswith(" job1 fix1 no-commit") for line in events), events)

    def test_no_commit_reports_on_open_pr(self):
        (self.job_dir / "fix1.md").write_text("Check only\n", encoding="utf-8")
        before = self._origin_head()
        res = self._run("job1", "fix1", "opencode", "test-model", case="no_commit")
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertEqual(self._origin_head(), before)
        calls = self._gh_calls()
        posts = [call for call in calls if call[:3] == ["api", "-X", "POST"]]
        self.assertTrue(posts, calls)
        self.assertEqual(posts[0][3], "repos/yesvus/ops/issues/7/comments")
        body_args = [arg for arg in posts[0] if arg.startswith("body=")]
        self.assertTrue(body_args, posts[0])
        body = body_args[0][len("body="):]
        self.assertIn("ended without a commit", body)
        self.assertNotIn("hooks.example.invalid", body)

        (self.job_dir / "fix2.md").write_text("Check only\n", encoding="utf-8")
        res = self._run(
            "job1", "fix2", "opencode", "test-model", case="no_commit", fix_name="fix2",
            extra={"GH_CASE": "api_fail"},
        )
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertEqual(self._origin_head(), before)
        self.assertTrue(any(line.endswith(" job1 fix2 WARN no-commit report failed") for line in self._events()), self._events())

    def test_no_commit_skips_non_unique_pr(self):
        (self.job_dir / "fix1.md").write_text("Check only.\n", encoding="utf-8")
        head = {"ref": self.branch, "sha": self._origin_head(), "repo": {"full_name": "yesvus/ops"}}
        extra = {"OPEN_PRS": json.dumps([[{"number": 7, "head": head}, {"number": 8, "head": head}]])}
        res = self._run("job1", "fix1", "opencode", "test-model", case="no_commit", extra=extra)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertEqual(len(self._gh_calls()), 1)
        self.assertTrue(self._events()[-1].endswith("no unique open PR for the synced head"))

    def test_sigterm_is_bounded_when_runner_ignores_term(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        started_flag = self.root / "fix1.started"
        runner_pid_file = self.root / "fix1.runner.pid"
        extra = {
            "STARTED_FLAG": str(started_flag),
            "RUNNER_PID_FILE": str(runner_pid_file),
            "KOVAN_FIX_KILL_AFTER": "1",
        }
        runner_pid = None
        proc = subprocess.Popen(
            [str(SCRIPT), "job1", "fix1", "opencode", "test-model"], cwd=self.root,
            env=self._env("ignore_term", extra=extra),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not started_flag.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(started_flag.exists(), "runner never started")
            self.assertTrue((self.job_dir / "fix1.pid").exists())

            started = time.monotonic()
            proc.terminate()
            try:
                proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                self.fail("run-fix.sh did not exit within 10 seconds after SIGTERM")
            elapsed = time.monotonic() - started
            self.assertEqual(proc.returncode, 143)
            self.assertLess(elapsed, 10.0)
            self.assertFalse((self.job_dir / "fix1.pid").exists())
            self.assertFalse(list(self.job_dir.glob("fix1.tmp.*")))
            # The runner ignored SIGTERM, so only the process-group kill can
            # have removed it; a leftover would outlive the released lock.
            runner_pid = int(runner_pid_file.read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 3.0
            gone = False
            while time.monotonic() < deadline:
                try:
                    os.kill(runner_pid, 0)
                except ProcessLookupError:
                    gone = True
                    break
                try:
                    stat = Path(f"/proc/{runner_pid}/stat").read_text(encoding="utf-8", errors="replace")
                except FileNotFoundError:
                    gone = True
                    break
                if stat.rsplit(")", 1)[1].split()[0] == "Z":
                    gone = True
                    break
                time.sleep(0.05)
            self.assertTrue(gone, f"runner pid {runner_pid} survived run-fix.sh")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            for stream in (proc.stdout, proc.stderr):
                if stream:
                    stream.close()
            if runner_pid is not None:
                try:
                    os.kill(runner_pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

    def test_local_ahead_branch_is_refused(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        before = self._origin_head()
        (self.wt / "local.txt").write_text("left by an earlier run\n", encoding="utf-8")
        _git(self.wt, "add", "local.txt")
        _git(self.wt, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "local stray commit")
        self.assertNotEqual(
            _git(self.wt, "rev-parse", "HEAD").stdout.strip(), before,
        )
        res = self._run("job1", "fix1", "codex", "test-model")
        self.assertNotEqual(res.returncode, 0, res.stderr)
        self.assertTrue(
            any(line.endswith(" job1 fix1 FAIL local-ahead") for line in self._events()),
            self._events(),
        )
        self.assertEqual(self._calls(), [])
        self.assertEqual(self._origin_head(), before)

    def test_failure_paths_do_not_push(self):
        cases = (
            ("fail_with_commit", 17, "FAIL worker rc=17"),
            ("dirty_after", 1, "FAIL dirty-worktree-after-run patch=fix2.patch"),
            ("rewrite_history", 1, "FAIL history-rewritten"),
            ("branch_changed", 1, "FAIL branch-changed"),
        )
        for idx, (case, expected_rc, expected_event) in enumerate(cases, start=1):
            with self.subTest(case=case):
                _git(self.wt, "checkout", "-qf", self.branch)
                _git(self.wt, "reset", "-q", "--hard", f"origin/{self.branch}")
                _git(self.wt, "clean", "-fdq")
                name = f"fix{idx}"
                (self.job_dir / f"{name}.md").write_text("Spec\n", encoding="utf-8")
                before = self._origin_head()
                res = self._run("job1", name, "codex", "test-model", case=case, fix_name=name)
                self.assertEqual(res.returncode, expected_rc, res.stderr)
                self.assertEqual(self._origin_head(), before)
                self.assertFalse((self.job_dir / f"{name}.pid").exists() or list(self.job_dir.glob(f"{name}.tmp.*")))
                self.assertTrue(any(line.endswith(f" job1 {name} {expected_event}") for line in self._events()))
                if case == "fail_with_commit":
                    self.assertIn("Runner failed with error", (self.job_dir / f"{name}.summary").read_text(encoding="utf-8"))
                if case == "dirty_after":
                    patch = self.job_dir / f"{name}.patch"
                    saved = patch.read_text(encoding="utf-8")
                    self.assertIn("-committed\n+uncommitted\n", saved)
                    self.assertIn("+untracked\n", saved)
                    self.assertIn("GIT binary patch\n", saved)
                    status = _git(self.wt, "status", "--porcelain").stdout
                    self.assertIn("M  work.txt\n", status)
                    self.assertIn("?? leftover.tmp\n", status)
                    self.assertIn("?? \"new binary.bin\"\n", status)

    def test_failed_worker_saves_dirty_patch_without_pushing(self):
        name = "fix1"
        (self.job_dir / f"{name}.md").write_text("Spec\n", encoding="utf-8")
        before = self._origin_head()
        res = self._run("job1", name, "codex", "test-model", case="fail_dirty", fix_name=name)
        self.assertEqual(res.returncode, 17, res.stderr)
        self.assertEqual(self._origin_head(), before)
        patch = self.job_dir / f"{name}.patch"
        self.assertTrue(patch.is_file())
        self.assertEqual(_git(self.main_repo, "apply", "--check", str(patch), check=False).returncode, 0)
        self.assertTrue(any(line.endswith(f" job1 {name} FAIL worker rc=17") for line in self._events()))
        self.assertTrue(any(line.endswith(f" job1 {name} dirty-worktree patch={name}.patch") for line in self._events()))

    def test_dirty_finish_reports_failure_when_patch_cannot_be_saved(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        (self.job_dir / "fix1.patch").mkdir()
        before = self._origin_head()
        res = self._run("job1", "fix1", "codex", "test-model", case="dirty_after")
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertEqual(self._origin_head(), before)
        # `dirty-worktree` details follow `FAIL worker rc=N`, and the shared batch
        # log also takes `WARN` and `stalled fix=` lines: only outcomes are ordered.
        fields = [line.split(maxsplit=3) for line in self._events() if " job1 fix1 " in line]
        outcomes = [row[3] for row in fields if len(row) == 4 and row[3].startswith(("queued", "pushed", "no-commit", "FAIL"))]
        self.assertIn("FAIL dirty-worktree-after-run", outcomes, fields)
        self.assertEqual(outcomes[-1], "FAIL dirty-worktree-after-run", fields)
        self.assertEqual(list((self.job_dir / "fix1.patch").iterdir()), [])

    def test_dirty_patch_ignores_forced_diff_color(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        _git(self.wt, "config", "color.diff", "always")
        res = self._run("job1", "fix1", "codex", "test-model", case="dirty_after")
        self.assertEqual(res.returncode, 1, res.stderr)
        patch = self.job_dir / "fix1.patch"
        self.assertTrue(patch.is_file())
        self.assertNotIn(b"\x1b[", patch.read_bytes())

    def test_fetch_failure_propagates_nonzero_status(self):
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        _git(self.origin, "update-ref", "-d", f"refs/heads/{self.branch}")
        res = self._run("job1", "fix1", "codex", "test-model")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._calls(), [])
        failures = [line for line in self._events() if " job1 fix1 FAIL sync rc=" in line]
        self.assertTrue(failures, self._events())
        self.assertNotEqual(int(failures[-1].rsplit("rc=", 1)[1]), 0)

    def test_push_rejection_propagates_nonzero_status(self):
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        before = self._origin_head()
        res = self._run("job1", "fix1", "codex", "test-model", case="success")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._origin_head(), before)
        failures = [line for line in self._events() if " job1 fix1 FAIL push rc=" in line]
        self.assertTrue(failures, self._events())
        self.assertNotEqual(int(failures[-1].rsplit("rc=", 1)[1]), 0)

    def test_lock_queues_second_fix_behind_first(self):
        (self.job_dir / "fix1.md").write_text("fix1\n", encoding="utf-8")
        (self.job_dir / "fix2.md").write_text("fix2\n", encoding="utf-8")
        started_flag, release_gate, order_log = self.root / "fix1.started", self.root / "fix1.release", self.root / "order.log"
        extra = {"STARTED_FLAG": str(started_flag), "RELEASE_GATE": str(release_gate), "ORDER_LOG": str(order_log)}

        p1 = subprocess.Popen(
            [str(SCRIPT), "job1", "fix1", "opencode", "test-model"], cwd=self.root,
            env=self._env("queue", fix_name="fix1", extra=extra),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            deadline = time.monotonic() + 5.0
            while not started_flag.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(started_flag.exists(), "fix1 never started")

            p2 = subprocess.Popen(
                [str(SCRIPT), "job1", "fix2", "opencode", "test-model"], cwd=self.root,
                env=self._env("queue", fix_name="fix2", extra=extra),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not any(" job1 fix2 queued" in line for line in self._events()):
                    time.sleep(0.05)
                self.assertTrue(any(" job1 fix2 queued" in line for line in self._events()))
                self.assertIsNone(p2.poll(), "fix2 exited instead of queueing")
                self.assertEqual(order_log.read_text(encoding="utf-8").splitlines(), ["fix1:start"])

                release_gate.write_text("go\n", encoding="utf-8")
                _, err1 = p1.communicate(timeout=15)
                _, err2 = p2.communicate(timeout=15)
                self.assertEqual(p1.returncode, 0, err1)
                self.assertEqual(p2.returncode, 0, err2)
            finally:
                if p2.poll() is None:
                    p2.kill()
                    p2.wait()
                for s in (p2.stdout, p2.stderr):
                    if s:
                        s.close()
        finally:
            if p1.poll() is None:
                p1.kill()
                p1.wait()
            for s in (p1.stdout, p1.stderr):
                if s:
                    s.close()

        self.assertEqual(order_log.read_text(encoding="utf-8").splitlines(), ["fix1:start", "fix1:done", "fix2:start", "fix2:done"])
        subjects = _git(self.origin, "log", "-n", "2", "--format=%s", f"refs/heads/{self.branch}").stdout.splitlines()
        self.assertEqual(subjects, ["fix: fix2", "fix: fix1"])
        self.assertFalse((self.job_dir / "fix1.pid").exists())
        self.assertFalse((self.job_dir / "fix2.pid").exists())
