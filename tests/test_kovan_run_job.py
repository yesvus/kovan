"""Exercise Kovan dispatch without GitHub or provider access."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tools/kovan/run-job.sh"
PR = "https://github.com/yesvus/ops/pull/42"
AREA_LABELS = ("area:agents", "area:ci")

STUB = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

tool = Path(sys.argv[0]).name
args = sys.argv[1:]
case = os.environ["JOB_CASE"]
same_batch_claim = os.environ["SAME_BATCH_CLAIM"] == "1" or case in {"claimed", "fallback_claimed", "label_restore_failed"}
label_state = Path(os.environ["LABEL_STATE"])
if tool != "git" or "push" not in args or case != "helpers":
    with open(os.environ["CALLS"], "a") as stream:
        print(json.dumps([tool, *args]), file=stream)

if tool == "gh":
    if args[:2] == ["pr", "create"]:
        keyword = "Closes" if case in {"stacked_base", "stacked_no_keyword", "stacked_refs", "stacked_pin"} else "Refs"
        assert f"{keyword} #2045" in Path(args[args.index("--body-file") + 1]).read_text()
        if case == "pr":
            print("PR creation rejected", file=sys.stderr)
            sys.exit(19)
        print("https://github.com/yesvus/ops/pull/42")
    elif args[0] == "api" and "/pulls?state=open&per_page=100&page=" in args[1]:
        if case == "open_pr_failed":
            print("lookup rejected", file=sys.stderr)
            sys.exit(17)
        pages = json.loads(os.environ["OPEN_PR_PAGES"])
        print(json.dumps(pages.get(args[1].split("page=")[-1], [])))
    elif args[-1] == ".status.name // empty":
        if case == "status_read_failed":
            sys.exit(14)
        if case not in {"fallback_claimed", "fallback_elsewhere", "fallback_failed", "missing_status", "no_commit"}:
            print("In progress" if case in {"claimed", "claimed_elsewhere"} or (
                same_batch_claim and case != "label_restore_failed"
            ) else "In review" if case == "in_review" else "Triage" if case == "triage"
                else "Todo" if case == "label_claimed_todo" else "Backlog")
    elif args[-1] == '[.state, (.status.name // "")] | join("/")':
        current = os.environ["RESTORE_STATE"]
        if not current:
            sys.exit(14)
        print(current)
    elif args[-1] == '[.labels[].name]':
        if case == "labels_read_failed":
            print("Label read rejected", file=sys.stderr)
            sys.exit(14)
        print(json.dumps({"openhands_labeled": ["area:ci", "executor:openhands"],
                          "openhands_unlabeled": ["area:ci", "executor:openhands-other"]}.get(case, [])))
    elif args[-1] == '[.labels[].name]|index("in-progress")':
        if case == "fallback_failed":
            print("Label lookup rejected", file=sys.stderr)
            sys.exit(14)
        print(0 if label_state.exists() or case in {
            "fallback_claimed", "fallback_elsewhere", "label_restore_failed",
        } else "null")
    elif args == ["api", "-X", "POST", "repos/yesvus/ops/issues/2045/labels", "-f", "labels[]=in-progress"]:
        if case == "label_write_failed":
            print("Label write rejected", file=sys.stderr)
            sys.exit(97)
        label_state.touch()
    elif args == ["api", "-X", "DELETE", "repos/yesvus/ops/issues/2045/labels/in-progress"]:
        label_state.unlink(missing_ok=True)
    elif args[-1] == '[.labels[].name | select(startswith("area:"))] | .[]':
        if case == "area_lookup_failed":
            print("Area label lookup rejected", file=sys.stderr)
            sys.exit(14)
        if case == "area_dropped":
            print("area:kovan")
            print("area:CI")
        elif case == "area_dropped_all":
            print("area:CI")
        elif case != "no_area_labels":
            print("area:agents")
            print("area:ci")
    elif args[:4] == ["api", "-X", "POST", "repos/yesvus/ops/issues/42/labels"]:
        if case == "area_add_failed":
            print("Area label write rejected", file=sys.stderr)
            sys.exit(23)
    elif args[:3] == ["api", "-X", "PATCH"]:
        assert args[3] == "repos/yesvus/ops/issues/2045"
        if (case == "status_writes"
                or (case == "label_review_ok" and args[-1] == "status=In progress")
                or (case == "label_progress_ok" and args[-1] == "status=In review")
                or (case in {"report", "label_restore_failed"} and args[-1] == "status=Backlog")
                or (case in {"claim_write_failed", "label_write_failed", "setup_label_collision"}
                    and args[-1] == "status=In progress")):
            sys.exit(98)
    elif args[0] == "api" and any("/comments?" in arg for arg in args):
        assert "--paginate" in args
        current_batch = Path(os.environ["TEST_BATCH"]).name
        batches = ("day-other", current_batch) if same_batch_claim else (current_batch, "day-other")
        claims = [f"Claimed: Tezgah batch {batch} job old-job, branch old-branch." for batch in batches]
        if label_state.exists() and label_state.read_text():
            claims[1] = label_state.read_text()
        pages = [
            ["First page comment", claims[0]],
            ["Second page comment", claims[1], "Claimed: GitHub Actions bot comment"],
        ]
        claim_lookup = args[-1].startswith(".[] | select")
        if claim_lookup:
            assert 'startswith("Claimed: Tezgah batch")' in args[-1]
            assert "| last" not in args[-1]
        for page in pages:
            for body in page:
                if not claim_lookup or body.startswith("Claimed: Tezgah batch"):
                    print(body)
    elif args[:3] == ["api", "-X", "POST"] and args[-1].startswith("body=Claimed:"):
        if case == "claim_comment":
            print("Claim comment rejected", file=sys.stderr)
            sys.exit(15)
        if label_state.exists():
            label_state.write_text(args[-1].removeprefix("body="))
    elif args[:3] == ["api", "-X", "POST"] and args[-1].startswith("body=Job "):
        if case == "report":
            sys.exit(99)
elif tool == "git":
    options = []
    while args and args[0] == "-c":
        options.extend(args[:2])
        args = args[2:]
    git_dir = []
    if args and args[0].startswith("--git-dir="):
        git_dir.append(args.pop(0))
    if args[0] == "config":
        os.execv(os.environ["REAL_GIT"], [os.environ["REAL_GIT"], *options, *git_dir, *args])
    assert args[0] == "-C"
    command = args[2]
    git = os.environ["REAL_GIT"]
    if args[1] == "/workspace/ops":
        args[1] = os.environ["TEST_REPO"]
    if args[2:] == ["remote", "get-url", "--all", "origin"]:
        import subprocess

        result = subprocess.run([git, *options, *args], stdout=subprocess.PIPE)
        origin = os.fsencode(os.environ["TEST_ORIGIN"]) + b"\\n"
        selected_url = os.fsencode(os.environ["KOVAN_PUSH_URL"]) + b"\\n"
        for line in result.stdout.splitlines(keepends=True):
            sys.stdout.buffer.write(selected_url if line == origin else line)
        sys.exit(result.returncode)
    if command == "fetch":
        args = [os.environ["TEST_ORIGIN"] if a == os.environ["KOVAN_PUSH_URL"] else a for a in args]
    if command == "ls-remote" and "--get-url" not in args and case == "setup_ls_remote_error":
        print("Origin unreachable", file=sys.stderr)
        sys.exit(128)
    if command == "worktree" and args[3] == "list" and os.environ.get("BAD_PUSH_URL") == "1":
        import subprocess
        subprocess.run([git, *args[:2], "config", "remote.origin.pushurl", os.environ["TEST_DECOY"]], check=True)
    # Change the push URL after preflight to exercise the second check.
    if command == "worktree" and args[3] == "add" and case in {"setup_poisoned", "setup_multiple", "setup_mismatch"}:
        import subprocess
        origin, decoy = os.environ["TEST_ORIGIN"], os.environ["TEST_DECOY"]
        configs = {"setup_poisoned": [(f"url.{decoy}.pushInsteadOf", origin)],
                   "setup_multiple": [("remote.origin.pushurl", url) for url in (origin, decoy)],
                   "setup_mismatch": [("remote.origin.pushurl", decoy)]}
        for key, value in configs[case]:
            subprocess.run([git, *args[:2], "config", "--add", key, value], check=True)
    if command == "worktree" and args[3] == "add" and case in {
            "setup", "setup_branch_commit", "generic_worktree_helper"}:
        import subprocess
        subprocess.run([git, *args], check=True)
        if case == "setup_branch_commit":
            subprocess.run(
                [git, "-C", args[-2], "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "Setup commit", "--allow-empty"], check=True,
            )
        if case == "generic_worktree_helper":
            subprocess.run([git, "-C", args[-2], "config", "--worktree",
                            "credential.helper", "store"], check=True)
            sys.exit(0)
        print("Worktree creation rejected", file=sys.stderr)
        sys.exit(16)
    if command == "rev-list" and case in {"stacked_base", "stacked_no_keyword", "stacked_refs", "stacked_pin"}:
        os.execv(git, [git, *options, *args])
    if command == "rev-list" and case not in {"redirect", "global_redirect"}:
        print(0 if case.startswith("summary") or case == "no_commit" else 1)
    elif command == "push" and case == "helpers":
        import subprocess

        assert os.environ["GIT_CONFIG_GLOBAL"] == "/dev/null"
        assert args[-2] == os.environ["KOVAN_PUSH_URL"]
        result = subprocess.run(
            [git, *options, *args[:2], "credential", "fill"],
            input=f"url={args[-2]}\\n\\n", capture_output=True, text=True, check=True,
        )
        assert "password=fake" in result.stdout
        assert "password=old" not in result.stdout
    elif command == "push" and case == "push":
        print("Push rejected", file=sys.stderr)
        sys.exit(18)
    elif command == "log":
        print("fix(kovan): test dispatch (#17)  ")
    else:
        os.execv(git, [git, *options, *args])
elif tool == "codex":
    job = Path(args[args.index("--add-dir") + 1])
    scratch = Path(os.environ["TMPDIR"])
    assert os.environ["TMP"] == os.environ["TEMP"] == str(scratch) and scratch.parent == job and scratch.stat().st_mode & 0o777 == 0o700
    (scratch / "worker-file").write_text("temporary")
    (job / "keep").write_text("preserve")
    (scratch / "outside").symlink_to(job)
    for var in ("GH_TOKEN", "KOVAN_PROJECT_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                "GITHUB_ENTERPRISE_TOKEN", "SSH_AUTH_SOCK", "DOCKER_AUTH_CONFIG"):
        assert var not in os.environ
    assert Path(os.environ["GH_CONFIG_DIR"]).name == "nogh"
    assert os.environ["GIT_CONFIG_KEY_0"] == "credential.helper"
    assert os.environ["GIT_CONFIG_VALUE_0"] == ""
    assert os.environ["GIT_SSH_COMMAND"] == "false"
    if case == "leftover":
        Path("worker-change").write_text("uncommitted worker change")
    if case in {"stacked_base", "stacked_no_keyword", "stacked_refs", "stacked_pin"}:
        import subprocess

        subprocess.run(
            [os.environ["REAL_GIT"], "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "-qm", "Child", "--allow-empty"], check=True,
        )
        if case == "stacked_base":
            (job / "summary.md").write_text("## Issue\\n\\nCloses #2045\\n")
        if case == "stacked_refs":
            (job / "summary.md").write_text("## Issue\\n\\nRefs #2045\\n")
    if case in {"redirect", "global_redirect", "helpers"}:
        import subprocess

        def git(*cmd):
            subprocess.run([os.environ["REAL_GIT"], "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", *cmd], check=True)

        origin, decoy = os.environ["TEST_ORIGIN"], os.environ["TEST_DECOY"]
        git("commit", "-qm", "fix: worker change", "--allow-empty")
        if case == "redirect":
            git("config", "extensions.worktreeConfig", "true")
            git("config", "--worktree", "remote.origin.url", decoy)
            git("config", "--worktree", "remote.origin.pushurl", decoy)
            git("config", f"url.{decoy}.insteadOf", origin)
            git("config", f"url.{decoy}.pushInsteadOf", origin)
        elif case == "global_redirect":
            git("config", "--global", f"url.{decoy}.insteadOf", origin)
            git("config", "--global", f"url.{decoy}.pushInsteadOf", origin)
        else:
            git("config", "--global", "--replace-all", "credential.https://push.example.invalid.helper", "false")
    if case == "summary_marker":
        job = Path(args[args.index("--add-dir") + 1])
        (job / "summary.md").write_text("WORKER-SECRET-MARKER\\nNo change needed.\\n")
    if case in {"author", "report", "claim_write_failed", "label_restore_failed"}:
        print("outside the last 20 lines", file=sys.stderr)
        print("Environment:", file=sys.stderr)
        for _ in range(22):
            print("environment dump content", file=sys.stderr)
        print(file=sys.stderr)
        for line in ("tOkEn fake-token-value", "ghp_fakevalue", "github_pat_fake",
                     "WORKER-SECRET-MARKER",
                     "Authorization: foo", "api-key: foo", "PRIVATE_VAR=hide-me",
                     'DOCKER_AUTH_CONFIG: {"auths":{"registry.example":{"auth":"fake-registry-value"}}}',
                     "docker_auth_config: fake-config-value",
                     '{"AuThS" : {}}', '{"AuTh" : "fake-auth-value"}'):
            print(line, file=sys.stderr)
        print("Worker rejected the task", file=sys.stderr)
        sys.exit(17)
"""


GENERIC_CASES = {"generic_helper", "generic_system_helper", "generic_local_helper",
                 "generic_onbranch_helper", "generic_worktree_helper"}
SCOPE_CASES = {"missing_scope", "empty_scope"}


class KovanRunJobMixin(unittest.TestCase):
    gh_stub = STUB
    codex_stub = None
    prepare_base = None
    accounting_keys = (
        "usage wall_seconds tier task_class tokens_in tokens_out tokens_reason quota_delta quota_reason estimated exit_code "
        "prereview_status prereview_skip_reason prereview_findings prereview_fix_committed"
    ).split()
    def run_job(self, case, *, installed=False, same_batch_claim=False, label_state=None, label_writes=(),
                pr_label_writes=(), risk_label_write="risk:medium", restore_state="open/In progress",
                restore_skip=None, bad_push_url=False, model="test-model", task_class=None, branch_suffix=None,
                requested_base=None, default_branch="main", broker_env=None, open_pr_pages=None, wrap_launcher=None):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            git_env = {**os.environ, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"}
            system_config = root / "gitconfig-system"
            system_config.write_text("", encoding="utf-8")
            batch = root / ("day-other" if case.startswith("label_claimed_") else "day-20261126")
            batch.mkdir()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            calls_file = root / "calls"
            calls_file.touch()
            for name in ("gh", "git", "codex"):
                stub = bin_dir / name
                stub.write_text({"gh": self.gh_stub, "codex": self.codex_stub}.get(name) or STUB)
                stub.chmod(0o755)
            if case == "setup_ls_remote_timeout":
                stub = bin_dir / "timeout"
                stub.write_text('#!/bin/sh\n[ "$1 $2 $5" = "20 git ls-remote" ] || exit 99\nexit 124\n')
                stub.chmod(0o755)
            for name in ("author.md", "review.md"):
                (batch / name).write_text("Work on {{ISSUE}} in {{BRANCH}} at {{DIR}}.")
            if case == "setup_template":
                (batch / "review.md").unlink()
            (batch / "job1").mkdir()
            if case != "missing_scope":
                (batch / "job1/scope.md").write_text("" if case == "empty_scope" else "Do the work.\n")
            if installed:
                script = Path(shutil.copy2(SCRIPT, batch))
                for name in ("repository.sh", "board.sh", "accounting.sh", "prereview.sh"):
                    shutil.copy2(SCRIPT.with_name(name), batch)
                if case != "missing_risk_floor":
                    shutil.copy2(SCRIPT.parents[2] / "scripts/ci/pr_risk_floor.py", batch)
                overrides = {}
                if broker_env:
                    for name in ("kgh", "github_broker.py"):
                        shutil.copy2(SCRIPT.with_name(name), batch)
                base_branch = "day/2045-20261126"
            else:
                script = SCRIPT
                overrides = {"KOVAN_BATCH_DIR": str(batch), "KOVAN_BATCH_DATE": "20261127"}
                base_branch = "day/2045-20261127"
            branch = f"{base_branch}-{branch_suffix}" if branch_suffix else base_branch
            expected_branch = (
                f"{base_branch}-s2" if case in {"auto_suffix_s2", "auto_suffix_origin_only"}
                else f"{base_branch}-s3" if case in {"auto_suffix_s3_local", "auto_suffix_s3_origin"}
                else branch
            )
            repo = root / "repo"
            repo.mkdir()
            git = shutil.which("git")
            def repo_git(*args, check=True):
                return subprocess.run(
                    [git, "-C", str(repo), *args], check=check, capture_output=True, text=True, env=git_env,
                )

            repo_git("init", "-q", "-b", default_branch)
            if self.prepare_base:
                self.prepare_base(repo, repo_git)
            repo_git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                     "commit", "-qm", "Base", "--allow-empty")
            if case == "leftover":
                repo_git("config", "user.name", "Test")
                repo_git("config", "user.email", "test@example.invalid")
            origin, decoy = root / "origin.git", root / "decoy.git"
            for bare in (origin, decoy):
                repo_git("init", "-q", "--bare", str(bare))
            repo_git("remote", "add", "origin", str(origin))
            repo_git("push", "-q", "origin", default_branch)
            repo_git("symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{default_branch}")
            if requested_base == "feature/parent" or case == "stacked_base":
                repo_git("update-ref", "refs/remotes/origin/feature/parent", "HEAD")
                repo_git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                         "commit", "-qm", "Parent", "--allow-empty")
                repo_git("push", "-q", str(origin), "HEAD:refs/heads/feature/parent")
                parent_sha = repo_git("rev-parse", "HEAD").stdout.strip()
            if case == "stacked_missing":
                repo_git("update-ref", "refs/remotes/origin/feature/missing", "HEAD")
            origin_refs = repo_git("--git-dir", str(origin), "for-each-ref").stdout
            push_url = str(origin)
            if case in {"helpers"} | GENERIC_CASES:
                push_url = "https://push.example.invalid/ops.git"
                repo_git("config", "remote.origin.pushurl", push_url)
                if case == "generic_helper":
                    repo_git("config", "--global", "--add", "credential.helper", "store")
                elif case == "generic_local_helper":
                    repo_git("config", "credential.helper", "store")
                elif case == "generic_onbranch_helper":
                    (root / "gitconfig-include").write_text("[credential]\n\thelper = store\n")
                    repo_git("config", "includeIf.onbranch:day/.path", str(root / "gitconfig-include"))
                elif case == "generic_worktree_helper":
                    repo_git("config", "extensions.worktreeConfig", "true")
                elif case == "generic_system_helper":
                    system_config.write_text("[credential]\n\thelper = store\n", encoding="utf-8")
                else:
                    key = "credential.https://push.example.invalid.helper"
                    old_helper = bin_dir / "fake-credential-old"
                    old_helper.write_text("#!/bin/sh\nprintf 'username=old\\npassword=old\\n'\n")
                    old_helper.chmod(0o755)
                    helper = bin_dir / "fake-credential-current"
                    helper.write_text("#!/bin/sh\nprintf 'username=test\\npassword=fake\\n'\n")
                    helper.chmod(0o755)
                    repo_git("config", "--global", "--add", key, str(old_helper))
                    repo_git("config", "--global", "--add", key, "")
                    repo_git("config", "--global", "--add", key, str(helper))
            wt = batch / "job1/wt"
            if case in {"setup_existing_path", "setup_label_collision"}:
                wt.mkdir(parents=True, exist_ok=True)
                (wt / "keep").write_text("existing")
            if case in {"setup_existing_branch", "setup_registered",
                        "setup_explicit_suffix_collision", "setup_ls_remote_error", "setup_ls_remote_timeout",
                        "auto_suffix_s2", "auto_suffix_s3_local", "auto_suffix_s3_origin"}:
                repo_git("branch", branch)
            if case == "setup_existing_branch":
                for suffix in range(2, 10):
                    repo_git("branch", f"{branch}-s{suffix}")
            if case == "auto_suffix_s3_local":
                repo_git("branch", f"{base_branch}-s2")
            if case == "auto_suffix_origin_only":
                repo_git("push", "-q", "origin", f"HEAD:refs/heads/{base_branch}")
            if case == "auto_suffix_s3_origin":
                repo_git("push", "-q", "origin", f"HEAD:refs/heads/{base_branch}-s2")
            if case == "setup_registered":
                repo_git("worktree", "add", "-q", str(wt), branch)
                shutil.rmtree(wt)
            cmd = [str(script), "job1", "2045", "codex", model, "none", "none"]
            if branch_suffix is not None:
                cmd.append(branch_suffix)
            if requested_base is not None:
                cmd.extend(("--base", requested_base))
            if wrap_launcher:
                cmd = wrap_launcher(batch, bin_dir, cmd)
            result = subprocess.run(
                cmd,
                cwd=root,
                env={
                    "PATH": f"{bin_dir}{os.pathsep}{os.defpath}",
                    "HOME": str(home),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_SYSTEM": str(system_config),
                    "KOVAN_PUSH_URL": push_url,
                    "CALLS": str(calls_file),
                    "LABEL_STATE": str(label_state or root / "label"),
                    "JOB_CASE": case,
                    "OPEN_PR_PAGES": json.dumps(open_pr_pages or {}),
                    "BAD_PUSH_URL": str(int(bad_push_url)),
                    "RESTORE_STATE": restore_state,
                    "SAME_BATCH_CLAIM": str(int(same_batch_claim)),
                    "REAL_GIT": git,
                    "TEST_REPO": str(repo),
                    "TEST_ORIGIN": str(origin),
                    "TEST_DECOY": str(decoy),
                    "TEST_BATCH": str(batch),
                    **({"KOVAN_TASK_CLASS": task_class} if task_class is not None else {}),
                    **dict.fromkeys(("GH_TOKEN", "KOVAN_PROJECT_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                                     "GITHUB_ENTERPRISE_TOKEN", "SSH_AUTH_SOCK", "DOCKER_AUTH_CONFIG"), "fake"),
                    **overrides,
                    **(broker_env or {}),
                },
                # Broker mode starts a Python client for each GitHub call.
                capture_output=True, text=True, timeout=45 if broker_env else 15,
            )
            if case in {"redirect", "global_redirect"}:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(subprocess.check_output([git, "-C", str(decoy), "for-each-ref"], text=True, env=git_env), "")
                self.assertEqual(
                    subprocess.check_output([git, "-C", str(origin), "rev-parse", f"refs/heads/{branch}"], text=True, env=git_env),
                    repo_git("rev-parse", f"refs/heads/{branch}").stdout,
                )
            invalid_push = case in {"setup_poisoned", "setup_multiple", "setup_mismatch"}
            if invalid_push:
                self.assertEqual(repo_git("--git-dir", str(decoy), "for-each-ref").stdout, "")
                self.assertEqual(
                    repo_git("--git-dir", str(origin), "for-each-ref").stdout, origin_refs,
                )
                self.assertIn("Expected exactly one push URL", (batch / "job1/setup.log").read_text())
            if case == "helpers":
                for name in (old_helper, helper):
                    for path in (*batch.rglob("*.log"), batch / "job1/status", batch / "job1/log.txt"):
                        self.assertNotIn(name.name, path.read_text())
                    self.assertNotIn(name.name, result.stdout + result.stderr)
            calls = [json.loads(line) for line in calls_file.read_text().splitlines()]
            self.last_calls = calls
            if broker_env:
                if case == "success":
                    self.last_open_prs = (batch / "job1/open-prs.json").read_text()
                self.last_outcomes = [json.loads(line) for line in (batch / "outcomes.jsonl").read_text().splitlines()]
                return result, (batch / "events.log").read_text()
            status_path = batch / "job1/status"
            self.last_status = status_path.read_text() if status_path.exists() else ""
            if case in {"stacked_missing", "stacked_self", "stacked_invalid"}:
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertFalse(any(call[0] in {"gh", "codex"} for call in calls))
                self.assertFalse(wt.exists())
                self.assertEqual(repo_git("--git-dir", str(origin), "for-each-ref").stdout, origin_refs)
                return
            if case in {"stacked_no_parent_pr", "stacked_moved", "stacked_fork", "stacked_api_failure"}:
                return result
            if case in {"stacked_base", "stacked_no_keyword", "stacked_refs", "stacked_pin"}:
                base = "feature/parent" if requested_base == "feature/parent" else "main"
                pr_call = next(call for call in calls if call[:3] == ["gh", "pr", "create"])
                self.assertEqual(pr_call[pr_call.index("--base") + 1], base)
                tracking_sha = repo_git("rev-parse", f"refs/remotes/origin/{base}").stdout.strip()
                self.assertEqual(repo_git("-C", str(wt), "rev-parse", "HEAD^").stdout.strip(),
                                 parent_sha if base == "feature/parent" else tracking_sha)
                self.last_pr_body = (batch / "job1/pr-body.md").read_text()
            if case in {"success", "open_pr_failed"}:
                self.last_pr_body = (batch / "job1/pr-body.md").read_text()
                self.last_open_prs = (batch / "job1/open-prs.json").read_text()
            if case in GENERIC_CASES:
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("generic global credential.helper is not supported",
                              (batch / "job1/setup.log").read_text())
                self.assertEqual(repo_git("--git-dir", str(origin), "for-each-ref").stdout, origin_refs)
            if case in SCOPE_CASES:
                self.assertEqual(calls, [])
                self.assertIn("FAIL setup rc=1 missing or empty scope", (batch / "job1/status").read_text())
            skipped = {"claimed_elsewhere", "fallback_elsewhere", "fallback_failed", "in_review",
                       "label_claimed_backlog", "label_claimed_todo", "status_read_failed",
                       "triage", "openhands_labeled", "labels_read_failed"} | SCOPE_CASES
            blocked = invalid_push or case in skipped | {
                "label_write_failed", "claim_comment", "setup_label_collision",
                "setup_existing_branch", "setup_existing_path", "setup_registered",
                "setup_explicit_suffix_collision", "setup_ls_remote_error", "setup_ls_remote_timeout",
            } | GENERIC_CASES
            setup_ran = invalid_push or case in GENERIC_CASES
            self.assertEqual(
                ["git", "-C", "/workspace/ops", "worktree", "add", "-q", str(wt), expected_branch] in calls,
                not blocked or setup_ran,
            )
            self.assertEqual(any(call[0] == "codex" for call in calls),
                             not blocked and not case.startswith("setup"))
            if case in {"success", "author"}:
                self.assertFalse(list((batch / "job1").glob("tmp.*")))
                self.assertEqual((batch / "job1/keep").read_text(), "preserve")
            registered = f"worktree {wt}" in repo_git("worktree", "list", "--porcelain").stdout.splitlines()
            branch_exists = repo_git("show-ref", "--verify", "--quiet", f"refs/heads/{expected_branch}",
                                     check=False).returncode == 0
            self.assertEqual(registered, case == "setup_registered" or setup_ran or
                             (not blocked and not case.startswith("setup")))
            self.assertEqual(branch_exists, registered or
                             case in {"setup_existing_branch", "setup_branch_commit",
                                      "setup_explicit_suffix_collision", "setup_ls_remote_error", "setup_ls_remote_timeout"})
            if case.startswith("auto_suffix_"):
                self.suffix_head = repo_git("-C", str(wt), "symbolic-ref", "--quiet", "HEAD").stdout.strip()
                self.suffix_prompt = (batch / "job1/author.md").read_text()
                self.suffix_pushed = repo_git("--git-dir", str(origin), "show-ref", "--verify", "--quiet",
                                             f"refs/heads/{expected_branch}", check=False).returncode
                self.suffix_events = (batch / "events.log").read_text().splitlines()
            if case == "setup_branch_commit":
                self.assertEqual(repo_git("rev-list", "--count", f"origin/main..{branch}").stdout.strip(), "1")
            self.assertEqual(wt.exists(), (registered and case != "setup_registered") or
                             case in {"setup_existing_path", "setup_label_collision"})
            if case in {"setup_existing_path", "setup_label_collision"}:
                self.assertEqual((wt / "keep").read_text(), "existing")
            if case not in SCOPE_CASES:
                context = (batch / "job1/issue.md").read_text()
                self.assertIn("First page comment", context)
                self.assertIn("Second page comment", context)
            records = [json.loads(line) for line in (batch / "outcomes.jsonl").read_text().splitlines()]
            self.assertEqual(len(records), 1)
            row = records[0]
            if wrap_launcher:
                return result, row
            self.assertEqual(row.pop("repo"), "yesvus/ops")
            messages = [
                line.split(maxsplit=3)[3]
                for line in (batch / "job1/status").read_text().splitlines()
            ]
            if row["stage"] in {"claim", "setup"}:
                self.assertFalse(any(message.startswith("start ") for message in messages))
            elif case == "success":
                non_warn = [message for message in messages if not message.startswith("WARN ")]
                self.assertTrue(non_warn and non_warn[0].startswith("start "), messages)
            self.assertRegex(row.pop("started_at"), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            self.assertRegex(row.pop("finished_at"), r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
            head = row.pop("head")
            if row["outcome"] == "pr":
                self.assertRegex(head, r"^[0-9a-f]{40,64}$")
            else:
                self.assertIsNone(head)
            self.assertEqual(
                {key: row.pop(key) for key in ("job", "issue", "runner", "model")},
                {"job": "job1", "issue": "2045", "runner": "codex", "model": model},
            )
            self.last_kpi = {key: row.pop(key) for key in self.accounting_keys}
            events_path = batch / "events.log"
            self.last_events = events_path.read_text().splitlines() if events_path.exists() else []
            comments = [
                call[-1].removeprefix("body=")
                for call in calls
                if call[:5] == ["gh", "api", "-X", "POST", "repos/yesvus/ops/issues/2045/comments"]
            ]
            if not same_batch_claim and case not in skipped | {
                "claimed", "fallback_claimed", "label_restore_failed", "label_write_failed",
                "label_progress_ok",
            }:
                self.assertTrue(comments.pop(0).startswith("Claimed: Tezgah batch"))
            status_writes = [call[-1].removeprefix("status=") for call in calls
                             if call[:4] == ["gh", "api", "-X", "PATCH"]]
            self.assertEqual(
                [call[3] for call in calls if call[:3] == ["gh", "api", "-X"]
                 and call[4].startswith("repos/yesvus/ops/issues/2045/labels")],
                list(label_writes),
            )
            expected_pr_labels = list(pr_label_writes)
            if row["outcome"] == "pr" and risk_label_write and not broker_env:
                expected_pr_labels.append(risk_label_write)
            expected_pr_writes = [[
                "gh", "api", "-X", "POST", "repos/yesvus/ops/issues/42/labels",
                *[item for label in expected_pr_labels for item in ("-f", f"labels[]={label}")],
            ]] if expected_pr_labels else []
            self.assertEqual(
                [call for call in calls if call[:3] == ["gh", "api", "-X"]
                 and call[4] == "repos/yesvus/ops/issues/42/labels"],
                expected_pr_writes,
            )
            status_read_failed = case == "status_read_failed"
            self.assertEqual(any(call[-1].startswith("[.labels") for call in calls),
                             case not in {"in_review", "status_read_failed", "triage"} | SCOPE_CASES)
            if status_read_failed:
                self.assertIn("SKIP issue status unavailable", (batch / "job1/status").read_text())
            report_path = batch / "job1/report.log"
            report = report_path.read_text() if report_path.exists() else ""
            self.last_report = report
            restores = [line for line in report.splitlines() if line.startswith("skip status restore:")]
            self.assertEqual(restores, [f"skip status restore: {restore_skip}"] if restore_skip else [])
            if case == "status_writes":
                for status in ("In progress", "In review"):
                    self.assertIn(f"WARN failed to set issue status to {status}", report)
            if case == "label_progress_ok":
                self.assertIn("WARN failed to set issue status to In review", report)
            if case in {"report", "label_restore_failed"} and not restore_skip:
                self.assertIn("WARN failed to set issue status to Backlog", report)
            if case == "claim_write_failed":
                self.assertIn("WARN failed to set issue status to In progress", report)
            pr_attempts = sum(call[:3] == ["gh", "pr", "create"] for call in calls)
            if "In review" in status_writes:
                pr_call = next(i for i, call in enumerate(calls) if call[:3] == ["gh", "pr", "create"])
                review_call = next(i for i, call in enumerate(calls) if call[-1] == "status=In review")
                self.assertLess(pr_call, review_call)
            return result, row, comments, status_writes, pr_attempts


class KovanRunJobTest(KovanRunJobMixin):
    def test_push_ignores_worker_remote_config(self):
        _, row, _, _, _ = self.run_job("redirect", pr_label_writes=AREA_LABELS)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})

    def test_push_ignores_worker_global_config(self):
        _, row, _, _, _ = self.run_job("global_redirect", pr_label_writes=AREA_LABELS)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})

    def test_snapshots_https_helpers_without_logging_them(self):
        result, row, _, _, _ = self.run_job("helpers", pr_label_writes=AREA_LABELS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})

    def test_claim_failures_stop_dispatch(self):
        for case, code, logged, releases in (
            ("fallback_failed", 14, "Label lookup rejected", []),
            ("claim_comment", 15, "Claim comment rejected", ["In progress", "Backlog"]),
            ("label_write_failed", 97, "Label write rejected", ["In progress"]),
        ):
            with self.subTest(case=case):
                label_writes = ("POST",) if case == "label_write_failed" else ()
                result, row, comments, status_writes, pr_attempts = self.run_job(case, label_writes=label_writes)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(row, {"outcome": "failed", "stage": "claim", "pr": None})
                self.assertEqual((len(comments), status_writes, pr_attempts), (1, releases, 0))
                self.assertEqual(
                    comments[0],
                    f"Job job1 failed at claim (exit {code}). Runner: codex. Model: test-model. "
                    "The log stays in the batch directory and is not posted here.",
                )
                self.assertNotIn(logged, comments[0])

    def test_claim_lookup_uses_last_batch_claim_across_pages(self):
        result, row, comments, status_writes, pr_attempts = self.run_job(
            "claimed", pr_label_writes=AREA_LABELS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertEqual((comments, status_writes, pr_attempts), ([], ["In review"], 1))

        result, row, comments, status_writes, pr_attempts = self.run_job("claimed_elsewhere")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "no_change", "stage": "claim", "pr": None})
        self.assertEqual((comments, status_writes, pr_attempts), ([], [], 0))

    def test_failures_comment_once_and_release_claim(self):
        for case, stage, code, logged in (
            ("setup", "setup", 16, "Worktree creation rejected"),
            ("setup_branch_commit", "setup", 16, "Worktree creation rejected"),
            ("author", "author", 17, "Worker rejected the task"),
            ("report", "author", 17, "Worker rejected the task"),
            ("no_commit", "no_commit", 1, "No log lines available."),
            ("push", "push", 18, "Push rejected"),
            ("pr", "pr", 19, "PR creation rejected"),
        ):
            with self.subTest(case=case):
                result, row, comments, status_writes, pr_attempts = self.run_job(case)
                self.assertEqual(result.returncode, code, result.stderr)
                self.assertEqual(row, {"outcome": "failed", "stage": stage, "pr": None})
                restored = "Todo" if case == "no_commit" else "Backlog"
                self.assertEqual((len(comments), status_writes, pr_attempts),
                                 (1, ["In progress", restored], int(case == "pr")))
                self.assertEqual(
                    comments[0],
                    f"Job job1 failed at {stage} (exit {code}). Runner: codex. Model: test-model. "
                    "The log stays in the batch directory and is not posted here.",
                )
                self.assertNotIn(logged, comments[0])
                self.assertNotIn("WORKER-SECRET-MARKER", comments[0])

    def test_review_status_removes_owned_label(self):
        result, row, _, status_writes, pr_attempts = self.run_job(
            "label_review_ok", label_writes=("POST", "DELETE"), pr_label_writes=AREA_LABELS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertEqual((status_writes, pr_attempts), (["In progress", "In review"], 1))

    def test_failed_review_status_keeps_owned_label(self):
        # Without In review the legacy label is the only claim marker.
        with tempfile.TemporaryDirectory() as tmp:
            label_state = Path(tmp) / "label"
            label_state.write_text("Claimed: Tezgah batch day-20261126 job prior-job, branch prior-branch.")
            result, row, _, status_writes, pr_attempts = self.run_job(
                "label_progress_ok", label_state=label_state, label_writes=(),
                pr_label_writes=AREA_LABELS,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertEqual((status_writes, pr_attempts), (["In progress", "In review"], 1))

    def test_status_read_fallback(self):
        # fallback_claimed owns the legacy label, so In review drops it.
        for case, label_writes in (("fallback_claimed", ("DELETE",)), ("missing_status", ())):
            with self.subTest(case=case):
                result, row, _, status_writes, pr_attempts = self.run_job(
                    case, label_writes=label_writes, pr_label_writes=AREA_LABELS)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
                self.assertEqual((status_writes, pr_attempts), (["In progress", "In review"], 1))

    def test_status_read_failure_skips_without_claim_side_effects(self):
        result, row, comments, status_writes, pr_attempts = self.run_job("status_read_failed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "no_change", "stage": "claim", "pr": None})
        self.assertEqual((comments, status_writes, pr_attempts), ([], [], 0))

    def test_restores_status_when_open_and_still_in_progress(self):
        result, row, _, status_writes, pr_attempts = self.run_job("author", restore_state="open/In progress")
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(row, {"outcome": "failed", "stage": "author", "pr": None})
        self.assertEqual((status_writes, pr_attempts), (["In progress", "Backlog"], 0))

    def test_status_restore_skips_and_still_removes_owned_label(self):
        for current, reason in (
            ("closed/In progress", "issue is not open"),
            ("open/In review", "issue status is no longer In progress"),
            ("", "issue state or status unavailable"),
        ):
            with self.subTest(current=current):
                result, row, _, status_writes, pr_attempts = self.run_job(
                    "label_restore_failed", label_writes=("DELETE",),
                    restore_state=current, restore_skip=reason,
                )
                self.assertEqual(result.returncode, 17, result.stderr)
                self.assertEqual(row, {"outcome": "failed", "stage": "author", "pr": None})
                self.assertEqual((status_writes, pr_attempts), (["In progress"], 0))

    def test_failed_claim_write_leaves_prior_status_on_worker_failure(self):
        result, row, _, status_writes, pr_attempts = self.run_job("claim_write_failed", label_writes=("POST", "DELETE"))
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(row, {"outcome": "failed", "stage": "author", "pr": None})
        self.assertEqual((status_writes, pr_attempts), (["In progress"], 0))

    def test_failed_status_write_claim_blocks_later_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            label_state = Path(tmp) / "label"
            self.run_job("status_writes", label_state=label_state, label_writes=("POST",),
                         pr_label_writes=AREA_LABELS)
            for case in ("label_claimed_backlog", "label_claimed_todo"):
                with self.subTest(case=case):
                    result, row, comments, status_writes, pr_attempts = self.run_job(
                        case, label_state=label_state,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(row, {"outcome": "no_change", "stage": "claim", "pr": None})
                    self.assertEqual((comments, status_writes, pr_attempts), ([], [], 0))

    def test_release_removes_owned_label_when_status_restore_fails(self):
        result, row, _, status_writes, pr_attempts = self.run_job(
            "label_restore_failed", label_writes=("DELETE",),
        )
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(row, {"outcome": "failed", "stage": "author", "pr": None})
        self.assertEqual((status_writes, pr_attempts), (["In progress", "Backlog"], 0))

    def test_skips_claimed_label_without_status_and_native_in_review(self):
        for case in ("fallback_elsewhere", "in_review"):
            with self.subTest(case=case):
                result, row, comments, status_writes, pr_attempts = self.run_job(case)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(row, {"outcome": "no_change", "stage": "claim", "pr": None})
                self.assertEqual((comments, status_writes, pr_attempts), ([], [], 0))
