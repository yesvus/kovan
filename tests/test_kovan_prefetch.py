"""Exercise dispatcher pre-fetch in tools/kovan/run-fix.sh and run-job.sh."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

if __package__:
    from .test_kovan_run_fix import KovanRunFixFixture, _git
else:
    from test_kovan_run_fix import KovanRunFixFixture, _git

ROOT = Path(__file__).resolve().parents[1]
RUN_JOB = ROOT / "tools/kovan/run-job.sh"
PROMPT_NOTE = "The dispatcher has already fetched the base and PR head; do not run git fetch or pull."
JOB_PROMPT_NOTE = "The dispatcher has already fetched the base branch; do not run git fetch or pull."

JOB_GH_STUB = """#!/usr/bin/env python3
import json, os, sys

args = sys.argv[1:]
if args[:2] == ["pr", "create"]:
    print("https://github.com/yesvus/ops/pull/42")
elif args[:4] == ["api", "-X", "GET", "repos/yesvus/ops/pulls"]:
    print(json.dumps([{
        "head": {
            "ref": os.environ["PARENT_BRANCH"],
            "sha": os.environ["PARENT_SHA"],
            "repo": {"full_name": "yesvus/ops"},
        },
    }]))
elif args[0] == "api" and "/pulls?state=open&per_page=100&page=" in args[1]:
    print("[]")
elif args[-1] == ".status.name // empty":
    print("Todo")
elif args[-1] == '[.labels[].name]|index("in-progress")':
    print("null")
elif args[-1] == '[.labels[].name | select(startswith("area:"))] | .[]':
    print("area:agents")
elif args[-1] == '[.state, (.status.name // "")] | join("/")':
    print("open/In progress")
"""

JOB_GIT_STUB = """#!/usr/bin/env python3
import os, subprocess, sys

args = sys.argv[1:]
git = os.environ["REAL_GIT"]
if "/workspace/ops" in args:
    args[args.index("/workspace/ops")] = os.environ["TEST_REPO"]
if "fetch" in args:
    args = [os.environ["TEST_ORIGIN"] if a == os.environ["KOVAN_PUSH_URL"] else a for a in args]
if args[-4:] == ["remote", "get-url", "--all", "origin"]:
    result = subprocess.run([git, *args], stdout=subprocess.PIPE)
    origin = os.fsencode(os.environ["TEST_ORIGIN"]) + b"\\n"
    push_url = os.fsencode(os.environ["KOVAN_PUSH_URL"]) + b"\\n"
    for line in result.stdout.splitlines(keepends=True):
        sys.stdout.buffer.write(push_url if line == origin else line)
    sys.exit(result.returncode)
os.execv(git, [git, *args])
"""

JOB_CODEX_STUB = """#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path

for var in ("GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK"):
    assert var not in os.environ, f"leaked {var}"
assert os.environ["GIT_SSH_COMMAND"] == "false"
assert os.environ["GIT_CONFIG_KEY_0"] == "credential.helper"
assert os.environ["GIT_CONFIG_VALUE_0"] == ""

prompt = sys.argv[-1]
git = os.environ["REAL_GIT"]
base_ref = f"origin/{os.environ['EXPECTED_BASE']}"
seen = {
    "prompt": prompt,
    "origin_base": subprocess.check_output([git, "rev-parse", base_ref], text=True).strip(),
    "head": subprocess.check_output([git, "rev-parse", "HEAD"], text=True).strip(),
}
Path(os.environ["WORKER_OBSERVED"]).write_text(json.dumps(seen), encoding="utf-8")
subprocess.run(
    [git, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
     "commit", "-qm", "feat: worker change", "--allow-empty"],
    check=True,
)
"""


class KovanRunFixPrefetchTest(KovanRunFixFixture):
    def _push_peer_commit(self, branch, filename, content, message):
        peer = self.root / f"peer-{branch.replace('/', '-')}-{filename}"
        _git(self.root, "clone", "-q", "-b", branch, str(self.origin), str(peer))
        (peer / filename).write_text(content, encoding="utf-8")
        _git(peer, "add", filename)
        _git(peer, "-c", "user.name=Peer", "-c", "user.email=peer@example.invalid", "commit", "-qm", message)
        _git(peer, "push", "-q", "origin", branch)
        return _git(peer, "rev-parse", "HEAD").stdout.strip()

    def test_fetches_new_base_and_head_commits_visible_to_worker_and_logs_shas(self):
        new_base = self._push_peer_commit("main", "base-update.txt", "from main\n", "base update")
        new_head = self._push_peer_commit(self.branch, "head-update.txt", "from pr\n", "pr head update")
        observed = self.root / "observed.json"
        worker = self.bin_dir / "codex"
        worker.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, subprocess, sys\n"
            "from pathlib import Path\n"
            "for var in ('GH_TOKEN', 'GITHUB_TOKEN', 'SSH_AUTH_SOCK'):\n"
            "    assert var not in os.environ, f'leaked {var}'\n"
            "assert os.environ['GIT_SSH_COMMAND'] == 'false'\n"
            "assert os.environ['GIT_CONFIG_VALUE_0'] == ''\n"
            "seen = {\n"
            "    'prompt': sys.argv[-1],\n"
            "    'origin_main': subprocess.check_output(['git', 'rev-parse', 'origin/main'], text=True).strip(),\n"
            "    'origin_head': subprocess.check_output(['git', 'rev-parse', f\"origin/{os.environ['BRANCH']}\"], text=True).strip(),\n"
            "    'head': subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip(),\n"
            "}\n"
            "Path(os.environ['OBSERVED']).write_text(json.dumps(seen), encoding='utf-8')\n"
            "subprocess.run(\n"
            "    ['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',\n"
            "     'merge', '-q', '--no-edit', 'origin/main'],\n"
            "    check=True,\n"
            ")\n",
            encoding="utf-8",
        )
        worker.chmod(0o755)
        (self.job_dir / "fix1.md").write_text("Merge origin/main.\n", encoding="utf-8")

        res = self._run(
            "job1", "fix1", "codex", "test-model",
            extra={"OBSERVED": str(observed), "BRANCH": self.branch},
        )
        self.assertEqual(res.returncode, 0, res.stderr + "\n" + "\n".join(self._events()))
        seen = json.loads(observed.read_text(encoding="utf-8"))
        self.assertIn(PROMPT_NOTE, seen["prompt"])
        self.assertEqual(seen["origin_main"], new_base)
        self.assertEqual(seen["origin_head"], new_head)
        self.assertEqual(seen["head"], new_head)
        expected_event = f" job1 fix1 fetched base=main base_sha={new_base} head={self.branch} head_sha={new_head}"
        self.assertTrue(any(line.endswith(expected_event) for line in self._events()), self._events())
        self.assertEqual(
            _git(self.origin, "merge-base", "--is-ancestor", new_base, f"refs/heads/{self.branch}", check=False).returncode,
            0,
        )

    def test_base_fetch_failure_stops_before_worker_runs(self):
        _git(self.wt, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        _git(self.origin, "update-ref", "-d", "refs/heads/main")
        res = self._run("job1", "fix1", "codex", "test-model")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(self._calls(), [])
        events = self._events()
        self.assertTrue(any(" job1 fix1 FAIL sync rc=" in line for line in events), events)
        self.assertFalse(any(" job1 fix1 fetched " in line for line in events), events)
        self.assertFalse(any(" job1 fix1 start " in line for line in events), events)

    def test_fetch_uses_hardened_git_env(self):
        new_base = self._push_peer_commit("main", "base-update.txt", "clean\n", "base update")
        real_git = shutil.which("git")
        fetch_check = self.root / "fetch-env.json"
        git_stub = self.bin_dir / "git"
        git_stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "args = sys.argv[1:]\n"
            "if 'fetch' in args:\n"
            "    Path(os.environ['FETCH_CHECK']).write_text(json.dumps({\n"
            "        'args': args,\n"
            "        'global': os.environ.get('GIT_CONFIG_GLOBAL'),\n"
            "        'nosystem': os.environ.get('GIT_CONFIG_NOSYSTEM'),\n"
            "        'prompt': os.environ.get('GIT_TERMINAL_PROMPT'),\n"
            "        'no_replace': os.environ.get('GIT_NO_REPLACE_OBJECTS'),\n"
            "    }), encoding='utf-8')\n"
            "os.execv(os.environ['REAL_GIT'], [os.environ['REAL_GIT'], *args])\n",
            encoding="utf-8",
        )
        git_stub.chmod(0o755)
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")

        res = self._run(
            "job1", "fix1", "codex", "test-model",
            extra={"REAL_GIT": real_git, "FETCH_CHECK": str(fetch_check)},
        )
        self.assertEqual(res.returncode, 0, self._events())
        info = json.loads(fetch_check.read_text(encoding="utf-8"))
        self.assertEqual(info["global"], "/dev/null")
        self.assertEqual(info["nosystem"], "1")
        self.assertEqual(info["prompt"], "0")
        self.assertEqual(info["no_replace"], "1")
        self.assertIn("protocol.ext.allow=never", info["args"])
        self.assertIn("core.hooksPath=/dev/null", info["args"])
        self.assertIn("core.fsmonitor=false", info["args"])
        self.assertTrue(
            any(f" job1 fix1 fetched base=main base_sha={new_base} " in line for line in self._events()),
            self._events(),
        )


def _clean_git_env(home):
    env = {
        key: value for key, value in os.environ.items()
        if key not in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS")
        and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    env["HOME"] = str(home)
    env["GIT_CONFIG_GLOBAL"] = str(Path(home) / ".gitconfig")
    env.pop("XDG_CONFIG_HOME", None)
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


class KovanFetchOriginResolutionTest(unittest.TestCase):
    """The fetch must use the effective URL resolved without global config."""

    def setUp(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        self.root = Path(tmpdir.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.git_env = _clean_git_env(self.home)
        self.git = shutil.which("git")
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.fetch_log = self.root / "fetches.log"
        stub = self.bin / "git"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args = sys.argv[1:]\n"
            "if 'fetch' in args:\n"
            "    with open(os.environ['FETCH_LOG'], 'a', encoding='utf-8') as log:\n"
            "        log.write(json.dumps(args) + '\\n')\n"
            "os.execv(os.environ['REAL_GIT'], [os.environ['REAL_GIT'], *args])\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        self.origin = self.root / "origin.git"
        self.repo = self.root / "repo"
        self._git(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self._git(self.root, "init", "-q", "-b", "main", str(self.repo))
        self._git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                  "commit", "-qm", "Base", "--allow-empty")
        self._git(self.repo, "remote", "add", "origin", str(self.origin))
        self._git(self.repo, "push", "-q", "origin", "main")

    def _git(self, cwd, *args, check=True):
        return subprocess.run(
            [self.git, "-C", str(cwd), *args],
            check=check, capture_output=True, text=True, env=self.git_env,
        )

    def _push_peer_commit(self, branch, message):
        peer = self.root / f"peer-{branch.replace('/', '-')}"
        self._git(self.root, "clone", "-q", "-b", "main", str(self.origin), str(peer))
        if branch != "main":
            self._git(peer, "checkout", "-qb", branch)
        self._git(peer, "-c", "user.name=Peer", "-c", "user.email=peer@example.invalid",
                  "commit", "-qm", message, "--allow-empty")
        self._git(peer, "push", "-q", "origin", branch)
        return self._git(peer, "rev-parse", "HEAD").stdout.strip()

    def _run(self, expected_url, *, skip_check=False):
        check_block = "" if skip_check else """
if kovan_resolve_fetch_url -C "$2" >/dev/null; then
  printf 'check=pass\\n'
else
  printf 'check=fail\\n'
  exit 3
fi
"""
        script = f"""
set -eu
pgit() {{ git -c core.hooksPath=/dev/null -c core.fsmonitor=false "$@"; }}
repo_url=$1
push_url=$1
source {ROOT / 'tools/kovan/repository.sh'}
{check_block}
kovan_fetch_origin "$2" '+refs/heads/main:refs/remotes/origin/main'
printf 'fetched\\n'
"""
        return subprocess.run(
            ["bash", "-c", script, "test", expected_url, str(self.repo)],
            capture_output=True, text=True, timeout=30,
            env={
                **self.git_env,
                "PATH": f"{self.bin}{os.pathsep}{os.path.dirname(self.git)}{os.pathsep}{os.defpath}",
                "REAL_GIT": self.git,
                "FETCH_LOG": str(self.fetch_log),
                "GIT_SSH_COMMAND": "false",
            },
        )

    def _assert_no_fetch_ran(self):
        self.assertFalse(
            self.fetch_log.exists() and self.fetch_log.read_text(encoding="utf-8"),
            "a fetch ran despite the fetch URL mismatch",
        )

    def test_normal_fetch_succeeds(self):
        new_head = self._push_peer_commit("main", "Peer update")
        result = self._run(str(self.origin))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("check=pass", result.stdout)
        self.assertIn("fetched", result.stdout)
        self.assertEqual(
            self._git(self.repo, "rev-parse", "refs/remotes/origin/main").stdout.strip(),
            new_head,
        )
        fetches = self.fetch_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(fetches), 1, fetches)
        self.assertIn(str(self.origin), fetches[0])

    def test_fetch_uses_url_resolved_without_global_config(self):
        new_head = self._push_peer_commit("main", "Peer update")
        redirected = self.root / "redirected.git"
        self._git(self.root, "config", "--global",
                  f"url.{redirected}.insteadOf", str(self.origin))
        result = self._run(str(self.origin))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("check=pass", result.stdout)
        self.assertIn("fetched", result.stdout)
        self.assertEqual(
            self._git(self.repo, "rev-parse", "refs/remotes/origin/main").stdout.strip(),
            new_head,
        )
        fetches = self.fetch_log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(fetches), 1, fetches)
        self.assertIn(str(self.origin), fetches[0])
        self.assertNotIn(str(redirected), fetches[0])

    def test_origin_valid_only_after_global_rewrite_is_rejected_before_fetch(self):
        canonical = "https://github.com/yesvus/ops.git"
        new_head = self._push_peer_commit("main", "Peer update")
        self._git(self.repo, "remote", "set-url", "origin", "git@github.com:yesvus/ops.git")
        self._git(self.root, "config", "--global",
                  "url.https://github.com/.insteadOf", "git@github.com:")
        result = self._run(canonical)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("check=fail", result.stdout)
        self.assertNotIn("fetched", result.stdout)
        self._assert_no_fetch_ran()
        self.assertNotEqual(
            self._git(self.repo, "rev-parse", "refs/remotes/origin/main").stdout.strip(),
            new_head,
        )

    def test_local_two_step_insteadof_chain_is_rejected_before_fetch(self):
        canonical = "https://github.com/yesvus/ops.git"
        self._git(self.repo, "remote", "set-url", "origin", "kovan:ops")
        self._git(self.repo, "config", f"url.{canonical}.insteadOf", "kovan:ops")
        self._git(self.repo, "config", "url.https://other.example/repo.git.insteadOf", canonical)

        result = self._run(canonical)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("check=fail", result.stdout)
        self.assertNotIn("fetched", result.stdout)
        self._assert_no_fetch_ran()

        direct = self._run(canonical, skip_check=True)
        self.assertNotEqual(direct.returncode, 0, direct.stdout + direct.stderr)
        self.assertNotIn("fetched", direct.stdout)
        self._assert_no_fetch_ran()

    def test_local_rewrite_of_canonical_url_is_rejected_before_fetch(self):
        canonical = "https://github.com/yesvus/ops.git"
        self._git(self.repo, "remote", "set-url", "origin", canonical)
        self._git(self.repo, "config", "url.https://other.example/repo.git.insteadOf", canonical)

        result = self._run(canonical)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("check=fail", result.stdout)
        self.assertNotIn("fetched", result.stdout)
        self._assert_no_fetch_ran()

        direct = self._run(canonical, skip_check=True)
        self.assertNotEqual(direct.returncode, 0, direct.stdout + direct.stderr)
        self.assertNotIn("fetched", direct.stdout)
        self._assert_no_fetch_ran()


class KovanRunJobPrefetchTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.batch = self.root / "day-20261126"
        self.batch.mkdir()
        for name in ("author.md", "review.md"):
            (self.batch / name).write_text("Work on {{ISSUE}} in {{BRANCH}}.\n", encoding="utf-8")
        (self.batch / "job1").mkdir()
        (self.batch / "job1/scope.md").write_text("Do the work.\n", encoding="utf-8")
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        for name, body in (("gh", JOB_GH_STUB), ("git", JOB_GIT_STUB), ("codex", JOB_CODEX_STUB)):
            path = self.bin_dir / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o755)
        self.real_git = shutil.which("git")
        self.git_env = _clean_git_env(self.home)
        self.origin = self.root / "origin.git"
        self.repo = self.root / "repo"
        self._git(self.root, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self._git(self.root, "init", "-q", "-b", "main", str(self.repo))
        self._git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                  "commit", "-qm", "Base", "--allow-empty")
        self._git(self.repo, "remote", "add", "origin", str(self.origin))
        self._git(self.repo, "push", "-q", "origin", "main")
        self._git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")

    def _git(self, cwd, *args, check=True):
        return subprocess.run(
            [self.real_git, "-C", str(cwd), *args],
            check=check, capture_output=True, text=True, env=self.git_env,
        )

    def _push_peer_commit(self, branch, message):
        peer = self.root / f"peer-{branch.replace('/', '-')}"
        self._git(self.root, "clone", "-q", "-b", "main", str(self.origin), str(peer))
        if branch != "main":
            self._git(peer, "checkout", "-qb", branch)
        self._git(peer, "-c", "user.name=Peer", "-c", "user.email=peer@example.invalid",
                  "commit", "-qm", message, "--allow-empty")
        self._git(peer, "push", "-q", "origin", branch)
        return self._git(peer, "rev-parse", "HEAD").stdout.strip()

    def _run_job(self, *, requested_base=None, parent_sha=""):
        observed = self.root / "observed.json"
        cmd = [str(RUN_JOB), "job1", "2045", "codex", "test-model", "none", "none"]
        if requested_base is not None:
            cmd.extend(["--base", requested_base])
        env = {
            "PATH": f"{self.bin_dir}{os.pathsep}{os.defpath}",
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "KOVAN_BATCH_DIR": str(self.batch),
            "KOVAN_BATCH_DATE": "20261127",
            "KOVAN_PUSH_URL": str(self.origin),
            "REAL_GIT": self.real_git,
            "TEST_REPO": str(self.repo),
            "TEST_ORIGIN": str(self.origin),
            "WORKER_OBSERVED": str(observed),
            "EXPECTED_BASE": requested_base or "main",
            "PARENT_BRANCH": requested_base or "",
            "PARENT_SHA": parent_sha,
            "GH_TOKEN": "fake",
            "GITHUB_TOKEN": "fake",
            "SSH_AUTH_SOCK": "fake",
        }
        result = subprocess.run(cmd, cwd=self.root, env=env, capture_output=True, text=True, timeout=15)
        events = (self.batch / "events.log").read_text(encoding="utf-8").splitlines()
        return result, events, observed

    def test_default_base_fetches_new_commit_logs_sha_and_updates_worker_prompt(self):
        new_base = self._push_peer_commit("main", "New base commit")
        result, events, observed = self._run_job()
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + "\n".join(events))
        seen = json.loads(observed.read_text(encoding="utf-8"))
        self.assertIn(JOB_PROMPT_NOTE, seen["prompt"])
        self.assertEqual(seen["origin_base"], new_base)
        self.assertEqual(seen["head"], new_base)
        self.assertTrue(
            any(line.endswith(f" job1 #2045 fetched base=main base_sha={new_base}") for line in events),
            events,
        )

    def test_default_base_fetch_failure_stops_before_worker_runs(self):
        self._git(self.origin, "update-ref", "-d", "refs/heads/main")
        result, events, observed = self._run_job()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(observed.exists(), "worker ran despite fetch failure")
        self.assertTrue(any(" job1 #2045 FAIL setup rc=" in line for line in events), events)
        self.assertFalse(any(" job1 #2045 fetched " in line for line in events), events)
        self.assertFalse(any(" job1 #2045 start " in line for line in events), events)

    def test_stacked_base_fetches_new_commit_and_logs_sha(self):
        parent_sha = self._push_peer_commit("feature/parent", "Parent commit")
        result, events, observed = self._run_job(requested_base="feature/parent", parent_sha=parent_sha)
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + "\n".join(events))
        seen = json.loads(observed.read_text(encoding="utf-8"))
        self.assertIn(JOB_PROMPT_NOTE, seen["prompt"])
        self.assertEqual(seen["origin_base"], parent_sha)
        self.assertEqual(seen["head"], parent_sha)
        self.assertTrue(
            any(line.endswith(f" job1 #2045 fetched base=feature/parent base_sha={parent_sha}") for line in events),
            events,
        )

    def test_setup_rejects_local_two_step_insteadof_chain(self):
        canonical = "https://github.com/yesvus/ops.git"
        self._git(self.repo, "remote", "set-url", "--push", "origin", str(self.origin))
        self._git(self.repo, "remote", "set-url", "origin", "kovan:ops")
        self._git(self.repo, "config", f"url.{canonical}.insteadOf", "kovan:ops")
        self._git(self.repo, "config", "url.https://other.example/repo.git.insteadOf", canonical)

        result, events, observed = self._run_job()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(observed.exists(), "worker ran despite fetch URL rewrite")
        self.assertTrue(
            any(" job1 #2045 FAIL setup rc=1 origin fetch URL mismatch" in line for line in events),
            events,
        )
        self.assertFalse(any(" job1 #2045 fetched " in line for line in events), events)
        self.assertFalse(any(" job1 #2045 start " in line for line in events), events)
