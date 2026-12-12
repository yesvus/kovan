"""Exercise the dispatcher and drift audit against a fake gh executable."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
from unittest import TestCase
from unittest.mock import Mock

from tests.test_kovan_github_broker import FAKE, broker, github_response, serve
from tests.test_kovan_run_job import AREA_LABELS, KovanRunJobMixin, SCRIPT, STUB

DISPATCH_GRAPHQL = '''
if tool == "gh" and args[:2] == ["api", "graphql"]:
    if "--paginate" in args:
        assert "projectItems" in args[-3]
        if os.environ["RESTORE_STATE"] == "board-read-error":
            print("gh: Resource not accessible by personal access token", file=sys.stderr)
            sys.exit(1)
        if "repo=birted" in args:
            assert "owner=yesvus" in args and "number=251" in args
            print("OPEN|birted-item|project|field|Todo|Todo=todo|In progress=progress|"
                  "In review=review|Waiting Human=waiting")
            sys.exit(0)
        assert "number=2045" in args
        status = {"success": "Todo", "in_review": "Waiting Human", "author": "Todo",
                  "claim_write_failed": "Todo"}.get(case)
        if case in {"author", "claim_write_failed"} and any(
            "option=progress" in line for line in Path(os.environ["CALLS"]).read_text().splitlines()
        ):
            status = os.environ["RESTORE_STATE"].removeprefix("open/")
        if status and os.environ["RESTORE_STATE"] not in {"no-board", "no-board-todo"}:
            print(f"OPEN|item|project|field|{status}|Todo=todo|In progress=progress|"
                  "In review=review|Waiting Human=waiting")
    else:
        assert "updateProjectV2ItemFieldValue" in args[-1]
        item_id = next(a.split("=", 1)[1] for a in args if a.startswith("item="))
        assert {"project=project", "field=field"} <= set(args) and item_id in {"item", "birted-item"}
        if case == "success" and os.environ["RESTORE_STATE"] == "graphql-errors":
            print(json.dumps({"errors": [{"message": "fake GraphQL error"}]}))
        else:
            print(json.dumps({"data": {"updateProjectV2ItemFieldValue": {
                "projectV2Item": {"id": item_id},
            }}}))
    sys.exit(0)

if tool == "gh" and "repos/yesvus/birted/" in " ".join(args):
    if args[-1] == ".status.name // empty":
        print("gh: Issue is not on the project (HTTP 404)", file=sys.stderr)
        sys.exit(1)
    if args[-1] == '[.labels[].name]|index("in-progress")':
        print("null")
    elif args[-1] == '[.labels[].name | select(startswith("area:"))] | .[]':
        print("area:agents")
    elif args[0] == "api" and "/pulls?state=open&per_page=100&page=" in args[1]:
        print("[]")
    sys.exit(0)

if tool == "gh" and args[:4] == ["pr", "create", "-R", "yesvus/birted"]:
    print("https://github.com/yesvus/birted/pull/430")
    sys.exit(0)

if tool == "gh" and args[-1] == ".status.name // empty" and case in {"success", "in_review"}:
    if os.environ["RESTORE_STATE"] in {"no-board-todo", "board-read-error"}:
        print("Todo")
    else:
        print("In review" if case == "success" or os.environ["RESTORE_STATE"] == "no-board" else "Todo")
    sys.exit(0)

'''


class DispatcherBoardTests(KovanRunJobMixin):
    gh_stub = STUB.replace('if tool == "gh":', DISPATCH_GRAPHQL + 'if tool == "gh":', 1)

    def test_board_todo_beats_native_review_and_writes_board_first(self):
        result, row, _, native_writes, _ = self.run_job("success", pr_label_writes=AREA_LABELS)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(row["outcome"], "pr")
        self.assertEqual(native_writes, ["In progress", "In review"])
        writes = [next(arg for arg in call if arg.startswith(("option=", "status=")))
                  for call in self.last_calls if call[:4] == ["gh", "api", "-X", "PATCH"]
                  or any(arg.startswith("option=") for arg in call)]
        self.assertEqual(writes, ["option=progress", "status=In progress",
                                  "option=review", "status=In review"])
        self.assertFalse(any(call[-1] == ".status.name // empty" for call in self.last_calls))

    def test_graphql_errors_with_exit_zero_keep_the_claim_label(self):
        result, row, _, native_writes, _ = self.run_job(
            "success", pr_label_writes=AREA_LABELS, restore_state="graphql-errors",
            label_writes=["POST"],
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row["outcome"], "pr")
        self.assertEqual(native_writes, ["In progress", "In review"])
        for status in ("In progress", "In review"):
            self.assertIn(f"WARN failed to set Project 5 status to {status}", self.last_report)
        self.assertNotIn("fake GraphQL error", self.last_report)

    def test_waiting_human_skips_even_when_native_is_todo(self):
        result, _, _, native_writes, attempts = self.run_job("in_review")
        self.assertEqual(result.returncode, 0)
        self.assertIn("SKIP issue waiting on the Owner", self.last_status)
        self.assertEqual((native_writes, attempts), ([], 0))

    def test_issue_without_board_item_uses_native_status(self):
        result, _, _, _, _ = self.run_job("in_review", restore_state="no-board")
        self.assertEqual(result.returncode, 0)
        self.assertTrue(any(call[-1] == ".status.name // empty" for call in self.last_calls))
        self.assertIn("SKIP issue in review", self.last_status)

    def test_restore_checks_the_current_board_status(self):
        for state, expected in (("open/In progress", ["In progress", "Todo"]),
                                ("open/Waiting Human", ["In progress"])):
            with self.subTest(state=state):
                _, _, _, native_writes, _ = self.run_job(
                    "author", restore_state=state,
                    restore_skip=None if len(expected) == 2 else "issue status is no longer In progress",
                )
                self.assertEqual(native_writes, expected)
                self.assertEqual(
                    [arg for call in self.last_calls for arg in call if arg.startswith("option=")],
                    ["option=progress", "option=todo"][:len(expected)],
                )

    def test_native_write_failure_does_not_prevent_board_restore(self):
        _, _, _, native_writes, _ = self.run_job("claim_write_failed")
        self.assertEqual(native_writes, ["In progress", "Todo"])
        self.assertEqual(
            [arg for call in self.last_calls for arg in call if arg.startswith("option=")],
            ["option=progress", "option=todo"],
        )

    def test_broker_keeps_native_writes_with_project_graphql_enabled(self):
        def respond(method, url, headers, body=None):
            if method == "PATCH":
                return 200, {"status": {"name": body["status"]}}, {}
            return github_response(method, url, headers, body)

        sender = Mock(side_effect=respond)
        with serve(broker.Broker(Mock(get=lambda: FAKE), sender, Mock())) as env:
            result, events = self.run_job(
                "success", installed=True, requested_base="main",
                broker_env={**env, "KOVAN_PROJECT_GRAPHQL": "1"},
            )
        self.assertEqual(result.returncode, 0, events)
        self.assertIn("WARN broker lacks draft lifecycle operations", events)
        self.assertTrue(all(call[:3] == ["gh", "api", "graphql"]
                            for call in self.last_calls if call[0] == "gh"))
        self.assertEqual(
            [arg for call in self.last_calls for arg in call if arg.startswith("option=")],
            ["option=progress", "option=review"],
        )
        self.assertEqual([call.args[3]["status"] for call in sender.call_args_list
                          if call.args[0] == "PATCH"], ["In progress", "In review"])

    def test_cross_repo_job_moves_project_5_card_at_claim_and_pr_open(self):
        import shutil

        birted_url = "https://github.com/yesvus/birted.git"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            batch = root / "day-20261204"
            batch.mkdir()
            for name in ("author.md", "review.md"):
                (batch / name).write_text("Work on {{ISSUE}} in {{BRANCH}} at {{DIR}}.")
            (batch / "job1").mkdir()
            (batch / "job1/scope.md").write_text("Do the work.\n")
            repo, origin = root / "birted", root / "origin.git"
            git = shutil.which("git")
            git_env = {**os.environ, "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1"}
            for cmd in (
                ["init", "-q", "--bare", "-b", "main", str(origin)],
                ["init", "-q", "-b", "main", str(repo)],
                ["-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "-qm", "Base", "--allow-empty"],
                ["-C", str(repo), "remote", "add", "origin", str(origin)],
                ["-C", str(repo), "push", "-q", "origin", "main"],
                ["-C", str(repo), "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
                ["-C", str(repo), "remote", "set-url", "--push", "origin", birted_url],
            ):
                subprocess.run([git, *cmd], check=True, env=git_env)
            bin_dir = root / "bin"
            bin_dir.mkdir()
            calls_file = root / "calls"
            calls_file.touch()
            git_stub = (
                STUB
                .replace(
                    'if args[1] == "/workspace/ops":',
                    'if args[1] in {"/workspace/ops", "/workspace/birted"}:',
                )
                .replace(
                    'selected_url = os.fsencode(os.environ["KOVAN_PUSH_URL"]) + b"\\n"',
                    f'selected_url = b"{birted_url}\\n"',
                )
                .replace(
                    '    elif command == "log":',
                    '    elif command == "push":\n'
                    f'        assert args[-2] == "{birted_url}", args\n'
                    '        args[-2] = os.environ["TEST_ORIGIN"]\n'
                    '        os.execv(git, [git, *options, *args])\n'
                    '    elif command == "log":',
                )
            )
            for name, content in (("gh", self.gh_stub), ("git", git_stub), ("codex", STUB)):
                path = bin_dir / name
                path.write_text(content)
                path.chmod(0o755)
            result = subprocess.run(
                [str(SCRIPT), "job1", "251", "codex", "test-model", "none", "none",
                 "--repo", "yesvus/birted"],
                cwd=root, capture_output=True, text=True, timeout=15,
                env={
                    "PATH": f"{bin_dir}{os.pathsep}{os.defpath}", "HOME": str(home),
                    "GIT_CONFIG_NOSYSTEM": "1", "KOVAN_BATCH_DIR": str(batch),
                    "KOVAN_BATCH_DATE": "20261204", "KOVAN_PUSH_URL": birted_url,
                    "CALLS": str(calls_file), "LABEL_STATE": str(root / "label"),
                    "JOB_CASE": "success", "OPEN_PR_PAGES": "{}", "BAD_PUSH_URL": "0",
                    "RESTORE_STATE": "open/In progress", "SAME_BATCH_CLAIM": "0",
                    "REAL_GIT": git, "TEST_REPO": str(repo), "TEST_ORIGIN": str(origin),
                    "TEST_DECOY": str(root / "decoy.git"), "TEST_BATCH": str(batch),
                },
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            row = json.loads((batch / "outcomes.jsonl").read_text().splitlines()[-1])
            self.assertEqual((row["repo"], row["outcome"]), ("yesvus/birted", "pr"))
            calls = [json.loads(line) for line in calls_file.read_text().splitlines()]
            status_text = (batch / "job1/status").read_text()
        self.assertTrue(any(
            call[:3] == ["gh", "api", "graphql"] and "--paginate" in call
            and "owner=yesvus" in call and "repo=birted" in call and "number=251" in call
            for call in calls
        ), calls)
        mutations = [
            (i, next(arg for arg in call if arg.startswith("option=")))
            for i, call in enumerate(calls)
            if call[:3] == ["gh", "api", "graphql"] and "item=birted-item" in call
        ]
        self.assertEqual([opt for _, opt in mutations], ["option=progress", "option=review"])
        codex_idx = next(i for i, call in enumerate(calls) if call[0] == "codex")
        pr_idx = next(i for i, call in enumerate(calls)
                      if call[:4] == ["gh", "pr", "create", "-R"] and call[4] == "yesvus/birted")
        self.assertLess(mutations[0][0], codex_idx)
        self.assertLess(pr_idx, mutations[1][0])
        self.assertNotIn("WARN no Project 5 item", status_text)
        self.assertNotIn("WARN failed to read Project 5 item", status_text)

    def test_missing_board_item_writes_native_status_and_logs_warn(self):
        result, row, _, native_writes, _ = self.run_job(
            "success", restore_state="no-board-todo", pr_label_writes=AREA_LABELS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row["outcome"], "pr")
        self.assertEqual(native_writes, ["In progress", "In review"])
        self.assertFalse(any(
            call[:3] == ["gh", "api", "graphql"] and any(arg.startswith("option=") for arg in call)
            for call in self.last_calls
        ))
        self.assertIn(
            "WARN no Project 5 item for yesvus/ops#2045; board status not updated",
            self.last_status,
        )
        self.assertNotIn("WARN failed to read Project 5 item", self.last_status)

    def test_board_lookup_error_logs_warn_and_continues(self):
        result, row, _, native_writes, _ = self.run_job(
            "success", restore_state="board-read-error", pr_label_writes=AREA_LABELS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row["outcome"], "pr")
        self.assertEqual(native_writes, ["In progress", "In review"])
        self.assertIn("WARN failed to read Project 5 item for yesvus/ops#2045", self.last_status)
        self.assertNotIn("WARN no Project 5 item", self.last_status)


AUDIT_GH = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
assert args[0] == "api"
data = json.loads(os.environ["GH_FIXTURE"])
if args[1] == "graphql":
    query = next(arg for arg in args if arg.startswith("query="))
    assert "--paginate" in args
    if "projectV2" in query:
        assert 'projectV2(number: 5)' in query
        rows = data["board"]
    elif "pullRequests" in query:
        repo = next(arg.split("=")[1] for arg in args if arg.startswith("repo="))
        rows = data["pulls"].get(repo, [])
    else:
        assert "closingIssuesReferences" in query and "id=pr" in args
        rows = data["links"]
elif args[1:3] == ["-X", "PATCH"]:
    with Path(os.environ["GH_WRITES"]).open("a") as out:
        print(args[3], args[5], file=out)
    print(args[5].removeprefix("status="))
    sys.exit(0)
else:
    assert "--paginate" in args
    assert args[1].endswith("/issues?state=open&per_page=100")
    repo = args[1].split("/")[2]
    rows = data["issues"].get(repo, [])
for row in rows:
    print(json.dumps(row))
'''


class StatusDriftTests(TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        gh = self.root / "gh"
        gh.write_text(AUDIT_GH)
        gh.chmod(0o755)
        self.writes = self.root / "writes"

    @staticmethod
    def board_item(number, status):
        return {"content": {"number": number, "state": "OPEN", "repository": {"nameWithOwner": "yesvus/ops"}},
                "fieldValueByName": {"name": status}, "isArchived": False}

    def audit(self, statuses, *, body="", links=(), more_links=False, fix=False):
        fixture = {
            "board": [self.board_item(n, board) for n, board, _ in statuses if board],
            "issues": {"ops": [{"number": n, "status": {"name": native}}
                               for n, _, native in statuses]},
            "pulls": {"ops": [{"id": "pr", "body": body, "closingIssuesReferences":
                               {"nodes": [] if more_links else links,
                                "totalCount": len(links)}}]},
            "links": links,
        }
        cmd = [SCRIPT.with_name("status-drift.sh")]
        if fix:
            cmd.append("--fix-native")
        result = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=5,
                                env={**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}",
                                     "GH_WRITES": str(self.writes), "GH_FIXTURE": json.dumps(fixture)})
        return result.stdout.splitlines()

    def test_reports_mismatches_and_review_without_open_pr(self):
        self.assertEqual(
            self.audit([(1, "Todo", "In review"), (2, "In review", "In review"),
                        (3, "", "In review")], body="Refs #10 and yesvus/birted#2"),
            ["yesvus/ops#1\tTodo\tIn review\tstatus mismatch",
             "yesvus/ops#1\tTodo\tIn review\tin review without an open PR",
             "yesvus/ops#2\tIn review\tIn review\tin review without an open PR",
             "yesvus/ops#3\t\tIn review\tin review without an open PR"],
        )
        self.assertFalse(self.writes.exists())

    def test_clean_when_aligned_and_review_has_pr_references(self):
        link = {"number": 4, "repository": {"nameWithOwner": "yesvus/ops"}}
        self.assertEqual(
            self.audit([(1, "Todo", "Todo"), (2, "Waiting Human", "In progress"),
                        (3, "In review", "In review"), (4, "In review", "In review")],
                       body="Refs #3", links=[link], more_links=True),
            [],
        )
        self.assertFalse(self.writes.exists())

    def test_fix_only_patches_mismatched_native_statuses(self):
        self.audit([(1, "Todo", "In review"), (2, "Waiting Human", "Todo"),
                    (3, "In review", "In review"), (4, "", "In review")], fix=True)
        self.assertEqual(self.writes.read_text().splitlines(),
                         ["repos/yesvus/ops/issues/1 status=Todo",
                          "repos/yesvus/ops/issues/2 status=In progress"])
