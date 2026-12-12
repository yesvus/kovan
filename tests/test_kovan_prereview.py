"""Exercise the bounded pre-PR review and fix pass in tools/kovan/run-job.sh."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "tools/kovan/run-job.sh"
PR_URL = "https://github.com/yesvus/ops/pull/77"

GH_STUB = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with open(os.environ["CALLS"], "a", encoding="utf-8") as stream:
    print(json.dumps(["gh", *args]), file=stream)

if args[:2] == ["pr", "create"]:
    print("https://github.com/yesvus/ops/pull/77")
elif args[0] == "api" and "/pulls?state=open&per_page=100&page=" in args[1]:
    print("[]")
elif args[-1] == ".status.name // empty":
    print("Todo")
elif args[-1] == "[.labels[].name]":
    print("[]")
elif args[-1] == '[.labels[].name]|index("in-progress")':
    print("null")
elif args[-1] == '[.labels[].name | select(startswith("area:"))] | .[]':
    print("area:agents")
elif args[:2] == ["api", "graphql"]:
    pass
elif args[0] == "api" and args[1] == "-X":
    pass
elif args[0] == "api" and any("/comments?" in arg for arg in args):
    pass
elif args[0] == "api" and "issues/2731" in args[1]:
    print("Issue 2731 body")
"""

GIT_STUB = """#!/usr/bin/env python3
import os
import subprocess
import sys

real_git = os.environ["REAL_GIT"]
args = sys.argv[1:]
options = []
while args and args[0] == "-c":
    options.extend(args[:2])
    args = args[2:]
if args and args[0] == "config":
    os.execv(real_git, [real_git, *options, *args])
if len(args) >= 2 and args[0] == "-C" and args[1] == "/workspace/ops":
    args[1] = os.environ["TEST_REPO"]
os.execv(real_git, [real_git, *options, *args])
"""

CODEX_STUB = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import subprocess
import sys
import time

args = sys.argv[1:]
job_dir = Path(args[args.index("--add-dir") + 1])
out_path = Path(args[args.index("-o") + 1])
prompt = args[-1]
git = os.environ["REAL_GIT"]
case = os.environ["PREREVIEW_CASE"]
count_file = job_dir / "author.count"
call_num = int(count_file.read_text()) + 1 if count_file.exists() else 1
count_file.write_text(str(call_num))

with open(os.environ["CALLS"], "a", encoding="utf-8") as stream:
    print(json.dumps(["codex", call_num, out_path.name]), file=stream)
(job_dir / f"codex-prompt-{call_num}.txt").write_text(prompt, encoding="utf-8")

def run_git(*git_args):
    subprocess.run(
        [git, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", *git_args],
        check=True,
    )

if call_num == 1:
    if case == "empty_diff":
        run_git("commit", "--allow-empty", "-qm", "chore: empty commit (#2731)")
    else:
        Path("app.py").write_text("def value():\\n    return 1\\n", encoding="utf-8")
        run_git("add", "app.py")
        run_git("commit", "-qm", "feat: add app.py (#2731)")
    (job_dir / "summary.md").write_text(
        f"## Summary\\nInitial change for {job_dir.name}. Refs #2731\\n", encoding="utf-8"
    )
    out_path.write_text("author done\\n", encoding="utf-8")
elif call_num == 2:
    if case == "concurrent_backup":
        time.sleep(0.3)
    backup_files = sorted(str(p) for p in job_dir.glob("summary-before-prereview*"))
    tmpdir_val = os.environ.get("TMPDIR", "")
    tmpdir_backup = (Path(tmpdir_val) / "summary-before-prereview.md").exists() if tmpdir_val else False
    (job_dir / "backup-check.json").write_text(
        json.dumps({"job_backups": backup_files, "tmpdir_backup_exists": tmpdir_backup}),
        encoding="utf-8",
    )
    if case in ("fix_commits", "concurrent_backup"):
        Path("app.py").write_text("def value():\\n    return 2\\n", encoding="utf-8")
        run_git("add", "app.py")
        run_git("commit", "-qm", "fix: address prereview findings (#2731)")
        (job_dir / "summary.md").write_text(
            f"## Summary\\nFixed prereview findings for {job_dir.name}. Refs #2731\\n", encoding="utf-8"
        )
    elif case == "fix_dirty":
        Path("app.py").write_text("def value():\\n    return 999\\n", encoding="utf-8")
        Path("untracked.tmp").write_text("dirty\\n", encoding="utf-8")
    elif case == "fix_rewrite":
        Path("app.py").write_text("def value():\\n    return 999\\n", encoding="utf-8")
        run_git("add", "app.py")
        run_git("commit", "--amend", "-qm", "fix: amended author commit (#2731)")
        (job_dir / "summary.md").write_text(
            "## Summary\\nRewritten summary. Refs #2731\\n", encoding="utf-8"
        )
    out_path.write_text("fix done\\n", encoding="utf-8")
"""

OPENCODE_STUB = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
import time

args = sys.argv[1:]
prompt = args[-1]
case = os.environ["PREREVIEW_CASE"]
count_file = Path(os.environ["REVIEWER_COUNT"])
call_num = int(count_file.read_text()) + 1 if count_file.exists() else 1
count_file.write_text(str(call_num))

with open(os.environ["CALLS"], "a", encoding="utf-8") as stream:
    print(json.dumps(["opencode", call_num, args[args.index("-m") + 1]]), file=stream)
Path(os.environ["REVIEWER_PROMPT"]).write_text(prompt, encoding="utf-8")

if case == "review_timeout":
    time.sleep(10)
elif case == "review_none":
    print("NONE")
else:
    print("- app.py:2: return 2 instead of 1")
    print("- app.py:1: add docstring for value()")
"""


def _start_prometheus_server(rows):
    payload = json.dumps({"status": "success", "data": {"resultType": "vector", "result": rows}}).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{server.server_port}"


class KovanPrereviewTests(unittest.TestCase):
    def run_prereview_case(
        self,
        case,
        *,
        reviewer_tool="opencode",
        reviewer_model="opencode-go/deepseek-v4.1-flash",
        extra_env=None,
        omit_prereview_script=False,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            batch = root / "day-20261207"
            batch.mkdir()
            (batch / "author.md").write_text("Work on #{{ISSUE}} in {{DIR}} on {{BRANCH}}.\n", encoding="utf-8")
            (batch / "review.md").write_text("Review #{{ISSUE}}.\n", encoding="utf-8")
            job_dir = batch / "job1"
            job_dir.mkdir()
            (job_dir / "scope.md").write_text("Implement app.py cleanly.\n", encoding="utf-8")

            git = shutil.which("git")
            git_env = {**os.environ, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"}
            origin = root / "origin.git"
            repo = root / "repo"
            subprocess.run([git, "init", "-q", "--bare", str(origin)], check=True, env=git_env)
            subprocess.run([git, "init", "-q", "-b", "main", str(repo)], check=True, env=git_env)
            subprocess.run([git, "-C", str(repo), "config", "user.name", "Test"], check=True, env=git_env)
            subprocess.run([git, "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True, env=git_env)
            (repo / "README.md").write_text("hello\n", encoding="utf-8")
            subprocess.run([git, "-C", str(repo), "add", "README.md"], check=True, env=git_env)
            subprocess.run([git, "-C", str(repo), "commit", "-qm", "initial"], check=True, env=git_env)
            subprocess.run([git, "-C", str(repo), "remote", "add", "origin", str(origin)], check=True, env=git_env)
            subprocess.run([git, "-C", str(repo), "push", "-q", "-u", "origin", "main"], check=True, env=git_env)
            subprocess.run([git, "-C", str(repo), "remote", "set-head", "origin", "main"], check=True, env=git_env)

            bin_dir = root / "bin"
            bin_dir.mkdir()
            for name, content in (
                ("gh", GH_STUB),
                ("git", GIT_STUB),
                ("codex", CODEX_STUB),
                ("opencode", OPENCODE_STUB),
            ):
                stub = bin_dir / name
                stub.write_text(content, encoding="utf-8")
                stub.chmod(0o755)

            calls_file = root / "calls.jsonl"
            calls_file.touch()
            author_count = root / "author.count"
            reviewer_count = root / "reviewer.count"
            reviewer_prompt = root / "reviewer-prompt.txt"
            system_config = root / "gitconfig-system"
            system_config.write_text("", encoding="utf-8")

            env = {
                "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
                "HOME": str(home),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_SYSTEM": str(system_config),
                "KOVAN_BATCH_DIR": str(batch),
                "KOVAN_PUSH_URL": str(origin),
                "REAL_GIT": git,
                "TEST_REPO": str(repo),
                "TEST_ORIGIN": str(origin),
                "CALLS": str(calls_file),
                "AUTHOR_COUNT": str(author_count),
                "REVIEWER_COUNT": str(reviewer_count),
                "REVIEWER_PROMPT": str(reviewer_prompt),
                "PREREVIEW_CASE": case,
                **(extra_env or {}),
            }

            script = SCRIPT
            if omit_prereview_script:
                script = Path(shutil.copy2(SCRIPT, batch))
                for name in ("repository.sh", "board.sh", "accounting.sh"):
                    shutil.copy2(SCRIPT.with_name(name), batch)

            result = subprocess.run(
                [str(script), "job1", "2731", "codex", "gpt-6-luna", reviewer_tool, reviewer_model],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )

            events = (batch / "events.log").read_text(encoding="utf-8").splitlines()
            outcomes = [
                json.loads(line)
                for line in (batch / "outcomes.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertEqual(
                result.returncode,
                0,
                f"stderr={result.stderr}\nevents={events}\nlog={(job_dir / 'log.txt').read_text(encoding='utf-8') if (job_dir / 'log.txt').exists() else ''}",
            )
            calls = [
                json.loads(line)
                for line in calls_file.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            pushed_head = subprocess.check_output(
                [git, "--git-dir", str(origin), "rev-parse", "refs/heads/day/2731-20261207"],
                text=True,
                env=git_env,
            ).strip()
            pushed_subject = subprocess.check_output(
                [git, "--git-dir", str(origin), "show", "-s", "--format=%s", pushed_head],
                text=True,
                env=git_env,
            ).strip()
            wt_status = subprocess.check_output(
                [git, "-C", str(job_dir / "wt"), "status", "--porcelain"],
                text=True,
                env=git_env,
            )
            wt_app = (job_dir / "wt/app.py").read_text(encoding="utf-8") if (job_dir / "wt/app.py").exists() else ""
            fix_prompt = (
                (job_dir / "codex-prompt-2.txt").read_text(encoding="utf-8")
                if (job_dir / "codex-prompt-2.txt").exists()
                else ""
            )
            rev_prompt = reviewer_prompt.read_text(encoding="utf-8") if reviewer_prompt.exists() else ""
            summary = (job_dir / "summary.md").read_text(encoding="utf-8") if (job_dir / "summary.md").exists() else ""
            backup_check = (
                json.loads((job_dir / "backup-check.json").read_text(encoding="utf-8"))
                if (job_dir / "backup-check.json").exists()
                else None
            )
            remaining_backups = sorted(p.name for p in job_dir.glob("summary-before-prereview*"))
            return {
                "result": result,
                "events": events,
                "outcome": outcomes[0],
                "calls": calls,
                "pushed_head": pushed_head,
                "pushed_subject": pushed_subject,
                "wt_status": wt_status,
                "wt_app": wt_app,
                "fix_prompt": fix_prompt,
                "reviewer_prompt": rev_prompt,
                "summary": summary,
                "backup_check": backup_check,
                "remaining_backups": remaining_backups,
            }

    def test_review_findings_triggers_fix_pass_and_pushes_fix_commit(self):
        run = self.run_prereview_case("fix_commits")
        self.assertEqual(run["result"].returncode, 0, run["result"].stderr)
        self.assertEqual(run["outcome"]["outcome"], "pr")
        self.assertEqual(run["outcome"]["pr"], PR_URL)
        self.assertEqual(run["outcome"]["head"], run["pushed_head"])
        self.assertEqual(run["outcome"]["prereview_status"], "ran")
        self.assertIsNone(run["outcome"]["prereview_skip_reason"])
        self.assertEqual(run["outcome"]["prereview_findings"], 2)
        self.assertIs(run["outcome"]["prereview_fix_committed"], True)
        self.assertEqual(run["pushed_subject"], "fix: address prereview findings (#2731)")
        self.assertIn("return 2", run["wt_app"])
        self.assertIn("Implement app.py cleanly.", run["reviewer_prompt"])
        self.assertIn("def value():", run["reviewer_prompt"])
        self.assertIn("app.py:2: return 2 instead of 1", run["fix_prompt"])
        self.assertIn("Implement app.py cleanly.", run["fix_prompt"])
        self.assertEqual([c for c in run["calls"] if c[0] == "codex"], [
            ["codex", 1, "author.out"],
            ["codex", 2, "prereview-fix.out"],
        ])
        self.assertEqual([c for c in run["calls"] if c[0] == "opencode"], [
            ["opencode", 1, "opencode-go/deepseek-v4.1-flash"],
        ])
        self.assertTrue(any("prereview done findings=2" in e for e in run["events"]), run["events"])
        self.assertTrue(any("prereview fix done committed=true" in e for e in run["events"]), run["events"])

    def test_review_none_skips_fix_pass(self):
        run = self.run_prereview_case("review_none")
        self.assertEqual(run["result"].returncode, 0, run["result"].stderr)
        self.assertEqual(run["outcome"]["outcome"], "pr")
        self.assertEqual(run["outcome"]["prereview_status"], "ran")
        self.assertIsNone(run["outcome"]["prereview_skip_reason"])
        self.assertEqual(run["outcome"]["prereview_findings"], 0)
        self.assertIs(run["outcome"]["prereview_fix_committed"], False)
        self.assertEqual(run["pushed_subject"], "feat: add app.py (#2731)")
        self.assertEqual([c for c in run["calls"] if c[0] == "codex"], [["codex", 1, "author.out"]])
        self.assertEqual(len([c for c in run["calls"] if c[0] == "opencode"]), 1)
        self.assertTrue(any("prereview done findings=0" in e for e in run["events"]), run["events"])
        self.assertFalse(any("prereview fix" in e for e in run["events"]), run["events"])

    def test_reviewer_none_skips_prereview(self):
        run = self.run_prereview_case("fix_commits", reviewer_tool="none", reviewer_model="none")
        self.assertEqual(run["result"].returncode, 0, run["result"].stderr)
        self.assertEqual(run["outcome"]["outcome"], "pr")
        self.assertEqual(run["outcome"]["prereview_status"], "skipped")
        self.assertEqual(run["outcome"]["prereview_skip_reason"], "disabled")
        self.assertIsNone(run["outcome"]["prereview_findings"])
        self.assertIsNone(run["outcome"]["prereview_fix_committed"])
        self.assertEqual([c for c in run["calls"] if c[0] == "opencode"], [])
        self.assertEqual([c for c in run["calls"] if c[0] == "codex"], [["codex", 1, "author.out"]])
        self.assertTrue(any("prereview skipped reason=disabled" in e for e in run["events"]), run["events"])

    def test_quota_blocked_skips_prereview(self):
        rows = [
            {"metric": {"provider": "opencode", "quota_type": "five_hour"}, "value": [0, "90"]},
            {"metric": {"provider": "opencode", "quota_type": "weekly"}, "value": [0, "20"]},
            {"metric": {"provider": "opencode", "quota_type": "monthly"}, "value": [0, "10"]},
        ]
        server, prom_url = _start_prometheus_server(rows)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        run = self.run_prereview_case("fix_commits", extra_env={"KOVAN_PROMETHEUS_URL": prom_url})
        self.assertEqual(run["result"].returncode, 0, run["result"].stderr)
        self.assertEqual(run["outcome"]["outcome"], "pr")
        self.assertEqual(run["outcome"]["prereview_status"], "skipped")
        self.assertEqual(run["outcome"]["prereview_skip_reason"], "quota_blocked")
        self.assertIsNone(run["outcome"]["prereview_findings"])
        self.assertIsNone(run["outcome"]["prereview_fix_committed"])
        self.assertEqual([c for c in run["calls"] if c[0] == "opencode"], [])
        self.assertTrue(any("prereview skipped reason=quota_blocked" in e for e in run["events"]), run["events"])

    def test_dirty_fix_pass_discards_changes_and_pushes_original_commit(self):
        run = self.run_prereview_case("fix_dirty")
        self.assertEqual(run["result"].returncode, 0, run["result"].stderr)
        self.assertEqual(run["outcome"]["outcome"], "pr")
        self.assertEqual(run["outcome"]["prereview_status"], "ran")
        self.assertIsNone(run["outcome"]["prereview_skip_reason"])
        self.assertEqual(run["outcome"]["prereview_findings"], 2)
        self.assertIs(run["outcome"]["prereview_fix_committed"], False)
        self.assertEqual(run["pushed_subject"], "feat: add app.py (#2731)")
        self.assertEqual(run["wt_status"], "")
        self.assertIn("return 1", run["wt_app"])
        self.assertTrue(
            any("prereview fix discarded committed=false reason=dirty_worktree" in e for e in run["events"]),
            run["events"],
        )

    def test_zero_review_timeout_falls_back_to_default(self):
        for value in ("0", "0s"):
            with self.subTest(value=value):
                run = self.run_prereview_case("review_none", extra_env={"KOVAN_PREREVIEW_TIMEOUT": value})
                self.assertEqual(run["result"].returncode, 0, run["result"].stderr)
                self.assertEqual(run["outcome"]["outcome"], "pr")
                self.assertEqual(run["outcome"]["prereview_status"], "ran")
                self.assertIsNone(run["outcome"]["prereview_skip_reason"])
                self.assertEqual(run["outcome"]["prereview_findings"], 0)
                self.assertEqual(len([c for c in run["calls"] if c[0] == "opencode"]), 1)
                self.assertTrue(
                    any("WARN prereview timeout invalid; using 10m" in e for e in run["events"]),
                    run["events"],
                )

    def test_review_timeout_skips_and_still_opens_pr(self):
        run = self.run_prereview_case("review_timeout", extra_env={"KOVAN_PREREVIEW_TIMEOUT": "1s"})
        self.assertEqual(run["result"].returncode, 0, run["result"].stderr)
        self.assertEqual(run["outcome"]["outcome"], "pr")
        self.assertEqual(run["outcome"]["pr"], PR_URL)
        self.assertEqual(run["outcome"]["prereview_status"], "skipped")
        self.assertEqual(run["outcome"]["prereview_skip_reason"], "timeout")
        self.assertIsNone(run["outcome"]["prereview_findings"])
        self.assertIsNone(run["outcome"]["prereview_fix_committed"])
        self.assertEqual(run["pushed_subject"], "feat: add app.py (#2731)")
        self.assertEqual([c for c in run["calls"] if c[0] == "codex"], [["codex", 1, "author.out"]])
        self.assertTrue(any("prereview skipped reason=timeout" in e for e in run["events"]), run["events"])

    def test_empty_diff_skips_prereview(self):
        run = self.run_prereview_case("empty_diff")
        self.assertEqual(run["result"].returncode, 0, run["result"].stderr)
        self.assertEqual(run["outcome"]["outcome"], "pr")
        self.assertEqual(run["outcome"]["prereview_status"], "skipped")
        self.assertEqual(run["outcome"]["prereview_skip_reason"], "empty_diff")
        self.assertIsNone(run["outcome"]["prereview_findings"])
        self.assertIsNone(run["outcome"]["prereview_fix_committed"])
        self.assertEqual([c for c in run["calls"] if c[0] == "opencode"], [])
        self.assertTrue(any("prereview skipped reason=empty_diff" in e for e in run["events"]), run["events"])

    def test_fix_pass_rewriting_history_is_discarded_and_author_commit_pushed(self):
        run = self.run_prereview_case("fix_rewrite")
        self.assertEqual(run["result"].returncode, 0, run["result"].stderr)
        self.assertEqual(run["outcome"]["outcome"], "pr")
        self.assertEqual(run["outcome"]["prereview_status"], "ran")
        self.assertIsNone(run["outcome"]["prereview_skip_reason"])
        self.assertEqual(run["outcome"]["prereview_findings"], 2)
        self.assertIs(run["outcome"]["prereview_fix_committed"], False)
        self.assertEqual(run["pushed_subject"], "feat: add app.py (#2731)")
        self.assertEqual(run["wt_status"], "")
        self.assertIn("return 1", run["wt_app"])
        self.assertIn("Initial change for job1.", run["summary"])
        self.assertEqual(run["remaining_backups"], [])
        self.assertTrue(
            any("prereview fix discarded committed=false reason=bad_ancestry" in e for e in run["events"]),
            run["events"],
        )

    def test_concurrent_jobs_use_distinct_job_dir_backup_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            batch = root / "day-20261207"
            batch.mkdir()
            (batch / "author.md").write_text("Work on #{{ISSUE}} in {{DIR}} on {{BRANCH}}.\n", encoding="utf-8")
            (batch / "review.md").write_text("Review #{{ISSUE}}.\n", encoding="utf-8")
            for job_id in ("job1", "job2"):
                job_dir = batch / job_id
                job_dir.mkdir()
                (job_dir / "scope.md").write_text(f"Implement app.py for {job_id}.\n", encoding="utf-8")

            git = shutil.which("git")
            git_env = {**os.environ, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"}
            origin = root / "origin.git"
            repo = root / "repo"
            subprocess.run([git, "init", "-q", "--bare", str(origin)], check=True, env=git_env)
            subprocess.run([git, "init", "-q", "-b", "main", str(repo)], check=True, env=git_env)
            subprocess.run([git, "-C", str(repo), "config", "user.name", "Test"], check=True, env=git_env)
            subprocess.run([git, "-C", str(repo), "config", "user.email", "test@example.invalid"], check=True, env=git_env)
            (repo / "README.md").write_text("hello\n", encoding="utf-8")
            subprocess.run([git, "-C", str(repo), "add", "README.md"], check=True, env=git_env)
            subprocess.run([git, "-C", str(repo), "commit", "-qm", "initial"], check=True, env=git_env)
            subprocess.run([git, "-C", str(repo), "remote", "add", "origin", str(origin)], check=True, env=git_env)
            subprocess.run([git, "-C", str(repo), "push", "-q", "-u", "origin", "main"], check=True, env=git_env)
            subprocess.run([git, "-C", str(repo), "remote", "set-head", "origin", "main"], check=True, env=git_env)

            bin_dir = root / "bin"
            bin_dir.mkdir()
            for name, content in (
                ("gh", GH_STUB),
                ("git", GIT_STUB),
                ("codex", CODEX_STUB),
                ("opencode", OPENCODE_STUB),
            ):
                stub = bin_dir / name
                stub.write_text(content, encoding="utf-8")
                stub.chmod(0o755)

            calls_file = root / "calls.jsonl"
            calls_file.touch()
            system_config = root / "gitconfig-system"
            system_config.write_text("", encoding="utf-8")

            procs = []
            for job_id, suffix in (("job1", "s1"), ("job2", "s2")):
                env = {
                    "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
                    "HOME": str(home),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_SYSTEM": str(system_config),
                    "KOVAN_BATCH_DIR": str(batch),
                    "KOVAN_PUSH_URL": str(origin),
                    "REAL_GIT": git,
                    "TEST_REPO": str(repo),
                    "TEST_ORIGIN": str(origin),
                    "CALLS": str(calls_file),
                    "REVIEWER_COUNT": str(batch / job_id / "reviewer.count"),
                    "REVIEWER_PROMPT": str(batch / job_id / "reviewer-prompt.txt"),
                    "PREREVIEW_CASE": "concurrent_backup",
                }
                procs.append((
                    job_id,
                    subprocess.Popen(
                        [
                            str(SCRIPT), job_id, "2731", "codex", "gpt-6-luna",
                            "opencode", "opencode-go/deepseek-v4.1-flash", suffix,
                        ],
                        cwd=root,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    ),
                ))

            seen_backups = {}
            for job_id, proc in procs:
                stdout, stderr = proc.communicate(timeout=30)
                self.assertEqual(proc.returncode, 0, f"{job_id} failed: stdout={stdout} stderr={stderr}")
                job_dir = batch / job_id
                check = json.loads((job_dir / "backup-check.json").read_text(encoding="utf-8"))
                self.assertFalse(check["tmpdir_backup_exists"], check)
                self.assertEqual(len(check["job_backups"]), 1, check)
                backup_path = Path(check["job_backups"][0])
                self.assertEqual(backup_path.parent.resolve(), job_dir.resolve())
                seen_backups[job_id] = str(backup_path.resolve())
                self.assertEqual(list(job_dir.glob("summary-before-prereview*")), [])

            self.assertNotEqual(seen_backups["job1"], seen_backups["job2"])

    def test_missing_prereview_script_skips_and_opens_pr(self):
        run = self.run_prereview_case("fix_commits", omit_prereview_script=True)
        self.assertEqual(run["result"].returncode, 0, run["result"].stderr)
        self.assertEqual(run["outcome"]["outcome"], "pr")
        self.assertEqual(run["outcome"]["pr"], PR_URL)
        self.assertEqual(run["pushed_subject"], "feat: add app.py (#2731)")
        self.assertEqual([c for c in run["calls"] if c[0] == "opencode"], [])
        self.assertEqual([c for c in run["calls"] if c[0] == "codex"], [["codex", 1, "author.out"]])
        self.assertTrue(
            any("prereview skipped: prereview.sh missing" in e for e in run["events"]),
            run["events"],
        )


if __name__ == "__main__":
    unittest.main()
