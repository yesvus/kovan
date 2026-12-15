import importlib.util
import io
import json
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("board_reconcile", ROOT / "tools/kovan/board-reconcile.py")
reconcile = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(reconcile)
FIXTURE = Path(__file__).parent / "fixtures/board_reconcile/snapshot.json"


HEAD_OID = "abcdef1234567890abcdef1234567890abcdef12"


class BoardReconcileTest(unittest.TestCase):
    def setUp(self):
        fixture = json.loads(FIXTURE.read_text())
        self.board, self.prs, self.issues = (fixture[key] for key in ("board", "prs", "issues"))

    def test_plan_and_protected_cards(self):
        for cid in ("I1", "I7"):
            self.board["cards"][cid]["status"] = "In progress"
        self.assertEqual(reconcile.plan(self.board, self.prs, self.issues), [
            ("ADD", "yesvus/ops#11", "P1", ""),
            ("MOVE", "yesvus/ops#11", "P1", "In progress"),
            ("ADD", "yesvus/ops#12", "P2", ""),
            ("MOVE", "yesvus/ops#12", "P2", "In review"),
            ("ASSIGN", "yesvus/ops#12", "P2", "yesvus"),
            ("FIELD", "yesvus/ops#12", "P2", "Merge"),
            ("MOVE", "yesvus/ops#12", "P2", "Waiting Human"),
            ("FIELD", "yesvus/ops#13", "P3", "Decision"),
            ("MOVE", "yesvus/ops#13", "P3", "Waiting Human"),
            ("ASSIGN", "yesvus/ops#18", "P8", "yesvus"),
            ("FIELD", "yesvus/ops#18", "P8", "Merge"),
            ("MOVE", "yesvus/ops#18", "P8", "Waiting Human"),
            ("MOVE", "yesvus/ops#5", "I5", "Triage"),
            ("MOVE", "yesvus/ops#15", "P5", "In progress"),
        ])

    def test_stale_review_and_missing_required_check_leave_pr_in_review(self):
        pr = self.prs[1]
        self.assertEqual(reconcile.human_step(pr), "Merge")
        pr["reviews"][0]["commit"]["oid"] = "previous-head"
        self.assertIsNone(reconcile.human_step(pr))
        pr["reviews"][0]["commit"]["oid"] = HEAD_OID
        pr["mergeStateStatus"] = "BLOCKED"
        self.assertIsNone(reconcile.human_step(pr))

    def test_request_changes_and_missing_verdict_do_not_move_to_waiting(self):
        pr = self.prs[2]
        self.assertIn(("MOVE", "yesvus/ops#13", "P3", "Waiting Human"),
                      reconcile.plan(self.board, [pr], []))
        for body in ("**Verdict: Request changes**", "Titiz failed to run", "Review complete"):
            with self.subTest(body=body):
                pr["reviews"].append(dict(pr["reviews"][0], body=body))
                self.assertEqual(reconcile.plan(self.board, [pr], []), [
                    ("UNASSIGN", "yesvus/ops#13", "P3", "yesvus"),
                ])
                pr["reviews"].pop()
        pr["reviews"][0]["body"] = "**Verdict: Comments**"
        self.assertEqual(reconcile.human_step(pr), "Decision")

    def test_unresolved_thread_does_not_move_to_waiting(self):
        pr = self.prs[2]

        def read(_, query, *, id, cursor):
            self.assertEqual(id, pr["id"])
            if "reviews(first: 100" in query:
                self.assertIn("state body", query)
                field, nodes, next_page = "reviews", pr["reviews"], False
            else:
                self.assertIn("reviewThreads(first: 100", query)
                self.assertIn("nodes { isResolved }", query)
                field = "reviewThreads"
                nodes = [{"isResolved": cursor is None}]
                next_page = cursor is None
            return {"node": {field: {"nodes": nodes, "pageInfo": {
                "hasNextPage": next_page, "endCursor": "next",
            }}}}

        with patch.object(reconcile, "graphql", side_effect=read):
            reconcile.fetch_review(pr)
        self.assertEqual(pr["reviewThreads"], [{"isResolved": True}, {"isResolved": False}])
        self.assertEqual(reconcile.plan(self.board, [pr], []), [
            ("UNASSIGN", "yesvus/ops#13", "P3", "yesvus"),
        ])
        pr["reviewThreads"].pop()
        self.assertEqual(reconcile.human_step(pr), "Decision")

    def test_ready_pr_moves_from_in_progress_to_in_review(self):
        pr = self.prs[3]
        self.board["cards"][pr["id"]]["status"] = "In progress"
        self.assertEqual(reconcile.plan(self.board, [pr], []), [
            ("MOVE", "yesvus/ops#14", "P4", "In review"),
        ])

    def test_draft_pr_moves_from_in_review_to_in_progress(self):
        pr = self.prs[4]
        self.board["cards"][pr["id"]]["status"] = "In review"
        self.assertEqual(reconcile.plan(self.board, [pr], []), [
            ("MOVE", "yesvus/ops#15", "P5", "In progress"),
        ])

    def test_no_status_draft_pr_moves_to_in_progress(self):
        pr = self.prs[4]
        self.assertIsNone(self.board["cards"][pr["id"]]["status"])
        self.assertEqual(reconcile.plan(self.board, [pr], []), [
            ("MOVE", "yesvus/ops#15", "P5", "In progress"),
        ])

    def test_no_status_ready_pr_moves_to_in_review(self):
        pr = self.prs[3]
        self.board["cards"][pr["id"]]["status"] = None
        self.assertEqual(reconcile.plan(self.board, [pr], []), [
            ("MOVE", "yesvus/ops#14", "P4", "In review"),
        ])

    def test_pr_not_on_board_is_added_with_status_from_draft_state(self):
        ready = self.prs[3]
        draft = self.prs[4]
        del self.board["cards"][ready["id"]]
        del self.board["cards"][draft["id"]]
        actions = reconcile.plan(self.board, [ready, draft], [])
        self.assertEqual(actions, [
            ("ADD", "yesvus/ops#14", "P4", ""),
            ("MOVE", "yesvus/ops#14", "P4", "In review"),
            ("ADD", "yesvus/ops#15", "P5", ""),
            ("MOVE", "yesvus/ops#15", "P5", "In progress"),
        ])

        for kind, _, cid, status in actions:
            if kind == "MOVE":
                self.board["cards"][cid] = dict(status=status, isArchived=False)
        for pr in (ready, draft):
            with self.subTest(draft=pr["isDraft"]):
                self.assertEqual(reconcile.plan(self.board, [pr], []), [])

    def test_draft_state_changes_respect_protected_columns(self):
        pr = self.prs[5]
        for status in ("Triage", "Backlog", "Done"):
            for draft in (False, True):
                with self.subTest(status=status, draft=draft):
                    self.board["cards"][pr["id"]]["status"] = status
                    pr["isDraft"] = draft
                    self.assertEqual(reconcile.plan(self.board, [pr], []), [])

    def test_non_core_issues_are_left_alone_and_reported(self):
        linked, unset = self.issues[0], self.issues[4]
        for issue in (linked, unset):
            issue["repository"]["nameWithOwner"] = "yesvus/other"
        pr = dict(self.prs[4], closing=[linked])
        self.board["cards"][pr["id"]]["status"] = "In progress"
        issues = [linked, unset]
        actions = reconcile.plan(self.board, [pr], issues)
        self.assertEqual(actions, [])
        now = datetime(2026, 12, 5, 5, tzinfo=timezone.utc)
        self.assertEqual(list(reconcile.report(self.board, [pr], issues, actions, now)), [
            "Waiting Human count: 1",
            "yesvus/ops#6: Waiting Human missing Human step, yesvus assignee",
            "yesvus/other#1: issue outside core repositories",
            "yesvus/other#5: issue outside core repositories",
        ])

    def test_project_3_only_pr_is_added_to_project_5(self):
        pr = self.prs[0]
        self.assertEqual(pr["projectItems"]["nodes"], [{"project": {"number": 3}}])
        self.assertEqual(reconcile.plan(self.board, [pr], []), [
            ("ADD", "yesvus/ops#11", "P1", ""),
            ("MOVE", "yesvus/ops#11", "P1", "In progress"),
        ])

    def test_owner_action_ignores_completed_items_and_template_placeholders(self):
        for body in (
            "## Owner action\n- [x] before merge: Confirm scope",
            "## Owner action\nOwner action: none, or before merge: [action] and/or after merge: [action]",
            "## Owner action\n- after merge: Confirm scope\n## Summary\nbefore merge: sample",
        ):
            with self.subTest(body=body):
                self.assertFalse(reconcile.owner_action(body))

    def test_hygiene_and_stale_report(self):
        now = datetime(2026, 12, 6, 6, tzinfo=timezone.utc)
        actions = reconcile.plan(self.board, self.prs, self.issues)
        self.assertEqual(list(reconcile.report(self.board, self.prs, self.issues, actions, now)), [
            "Waiting Human count: 4",
            "yesvus/ops#6: Waiting Human missing Human step, yesvus assignee",
            "yesvus/ops#11: In progress without a commit for more than 2 h",
            "yesvus/ops#14: In review without activity for 24 h",
            "yesvus/ops#15: In progress without a commit for more than 2 h",
        ])

    def test_stale_prs_are_printed_under_report_without_moves(self):
        prs = [self.prs[3], self.prs[4]]
        self.board["cards"]["P5"]["status"] = "In progress"
        now = datetime(2026, 12, 6, 6, tzinfo=timezone.utc)
        output = io.StringIO()
        with (patch.object(reconcile, "fetch_board", return_value=(self.board, [])),
              patch.object(reconcile, "fetch_prs", return_value=prs),
              patch.object(reconcile, "datetime", wraps=datetime) as clock,
              redirect_stdout(output)):
            clock.now.return_value = now
            self.assertEqual(reconcile.main(["--dry-run", "--repos", "ops"]), 0)
        self.assertEqual(output.getvalue().splitlines(), [
            "REPORT",
            "Waiting Human count: 1",
            "yesvus/ops#6: Waiting Human missing Human step, yesvus assignee",
            "yesvus/ops#14: In review without activity for 24 h",
            "yesvus/ops#15: In progress without a commit for more than 2 h",
        ])

    def test_apply_uses_runtime_ids_and_replanned_board_is_unchanged(self):
        actions = reconcile.plan(self.board, self.prs, self.issues)
        cards = self.board["cards"]
        pr_by_id = {pr["id"]: pr for pr in self.prs}

        def write(_, query, *, input):
            if "addProjectV2ItemById" in query:
                cid = input["contentId"]
                cards[cid] = dict(id=f"card-{cid}", status=None, human_step=None,
                                  isArchived=False, assignees=[], state="OPEN")
                return {"addProjectV2ItemById": {"item": {"id": cards[cid]["id"]}}}
            if "addAssigneesToAssignable" in query:
                self.assertEqual(input["assigneeIds"], ["owner"])
                pr_by_id[input["assignableId"]]["assignees"].append("yesvus")
                return {"addAssigneesToAssignable": {}}
            if "removeAssigneesFromAssignable" in query:
                self.assertEqual(input["assigneeIds"], ["owner"])
                cid = input["assignableId"]
                if cid in pr_by_id:
                    pr_by_id[cid]["assignees"] = [u for u in pr_by_id[cid]["assignees"] if u != "yesvus"]
                if cid in cards:
                    cards[cid]["assignees"] = [u for u in cards[cid]["assignees"] if u != "yesvus"]
                return {"removeAssigneesFromAssignable": {}}
            cid = input["itemId"].removeprefix("card-")
            self.assertIn("updateProjectV2ItemFieldValue", query)
            field_name, field = next((name, field) for name, field in self.board["fields"].items()
                                     if field["id"] == input["fieldId"])
            value = next(option["name"] for option in field["options"]
                         if option["id"] == input["value"]["singleSelectOptionId"])
            cards[cid]["status" if field_name == "Status" else "human_step"] = value
            return {"updateProjectV2ItemFieldValue": {}}

        with patch.object(reconcile, "graphql", side_effect=write):
            reconcile.apply(self.board, actions)
        self.assertTrue(all(issue["id"] in cards for issue in self.issues))
        self.assertEqual(reconcile.plan(self.board, self.prs, self.issues), [])

    def test_dry_run_only_calls_gh_with_queries(self):
        def read(cmd, *, input=None, **kwargs):
            self.assertEqual(cmd, ["gh", "api", "graphql", "--method", "POST", "--input", "-"])
            request = json.loads(input)
            query = request["query"].strip()
            self.assertTrue(query.startswith("query"), query)
            if "projectV2(number: 5)" in query:
                data = {"user": {"id": "owner", "projectV2": {"id": "project"}}}
            elif "repositoryOwner(login:" in query:
                data = {"repositoryOwner": {"repositories": {
                    "nodes": [dict(name=name, isArchived=False) for name in reconcile.CORE_REPOS],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }}}
            elif "repository(owner:" in query:
                data = {"repository": {"id": request["variables"]["name"]}}
            else:
                fields = {
                    "fields": [dict(field, name=name) for name, field in self.board["fields"].items()],
                    "items": [],
                    "pullRequests": [raw_pr] if request["variables"]["id"] == "ops" else [],
                    "closingIssuesReferences": [],
                }
                field = next(name for name in fields if f"{name}(first:" in query)
                data = {"node": {field: {"nodes": fields[field], "pageInfo": {"hasNextPage": False}}}}
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": data}), "")

        raw_pr = dict(self.prs[0], createdAt="2026-12-05T05:00:00Z", assignees={"nodes": []},
                      commits={"nodes": [{"commit": {"oid": "head", "committedDate": "2026-12-05T05:00:00Z",
                                                        "statusCheckRollup": None}}]})
        output = io.StringIO()
        with patch.object(reconcile.subprocess, "run", side_effect=read) as gh, redirect_stdout(output):
            self.assertEqual(reconcile.main(["--dry-run"]), 0)
        self.assertEqual(gh.call_count, 19)
        self.assertTrue(output.getvalue().startswith("ADD yesvus/ops#11\nMOVE yesvus/ops#11 In progress\nREPORT\n"))

    def test_repository_discovery_paginates_and_skips_archives_forks_and_exclusions(self):
        first = [dict(name=f"archived-{i}", isArchived=True) for i in range(98)]
        first.extend([dict(name="excluded", isArchived=False),
                      dict(name="ops", isArchived=False)])
        second = [dict(name="extra", isArchived=False),
                  dict(name="archived-extra", isArchived=True)]
        cursors = []

        def read(cmd, *, input=None, **kwargs):
            self.assertEqual(cmd, ["gh", "api", "graphql", "--method", "POST", "--input", "-"])
            request = json.loads(input)
            self.assertIn("isFork: false", request["query"])
            self.assertIn("ownerAffiliations: OWNER", request["query"])
            cursor = request["variables"]["cursor"]
            cursors.append(cursor)
            nodes, end = (first, "first-end") if cursor is None else (second, None)
            data = {"repositoryOwner": {"repositories": {
                "nodes": nodes,
                "pageInfo": {"hasNextPage": end is not None, "endCursor": end},
            }}}
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": data}), "")

        with (patch.object(reconcile, "EXCLUDED_REPOS", ("excluded",)),
              patch.object(reconcile.subprocess, "run", side_effect=read)):
            self.assertEqual(reconcile.discover_repos(), ["ops", "extra"])
        self.assertEqual(cursors, [None, "first-end"])

    def test_repos_override_bypasses_discovery_and_includes_non_core_prs(self):
        pr = dict(self.prs[0], repository={"nameWithOwner": "yesvus/extra"},
                  createdAt="2026-12-05T05:00:00Z", assignees={"nodes": []},
                  commits={"nodes": []})
        output = io.StringIO()

        def read(_, repo_id, __, field, *args):
            if field == "pullRequests" and repo_id == "extra":
                return [pr]
            return []

        with (patch.object(reconcile, "fetch_board", return_value=(self.board, [])),
              patch.object(reconcile, "discover_repos") as discover,
              patch.object(reconcile, "graphql", side_effect=lambda _, __, name: {
                  "repository": {"id": name},
              }) as graphql,
              patch.object(reconcile, "connection", side_effect=read),
              redirect_stdout(output)):
            self.assertEqual(reconcile.main(["--dry-run", "--repos", "ops,extra"]), 0)
        discover.assert_not_called()
        self.assertEqual([call.kwargs["name"] for call in graphql.call_args_list], ["ops", "extra"])
        self.assertIn("ADD yesvus/extra#11\nMOVE yesvus/extra#11 In progress\n", output.getvalue())

    def test_api_failure_names_operation_and_exits_nonzero(self):
        failure = subprocess.CalledProcessError(1, ["gh"], stderr="permission denied")
        error = io.StringIO()
        with patch.object(reconcile.subprocess, "run", side_effect=failure), redirect_stderr(error):
            self.assertEqual(reconcile.main(["--dry-run"]), 1)
        self.assertIn("look up Project 5: gh api exited 1: permission denied", error.getvalue())

    def test_human_merge_paths_matcher(self):
        for path in (
            "AGENTS.md",
            "CLAUDE.md",
            "docs/agents/roster.md",
            ".github/pull_request_template.md",
            "docs/github-labels.md",
            "docs/rfcs/README.md",
            "runbooks/argocd-auto-registration.md",
            "docs/secrets/SEALEDSECRETS_RETIREMENT.md",
            "decisions/2026-12-03-kanban.md",
            ".claude/skills/example/SKILL.md",
            "docs/check-ins/2026-11.md",
            ".github/workflows/ci.yml",
            ".github/workflows/nested/ci.yml",
        ):
            with self.subTest(matched_path=path):
                self.assertTrue(reconcile.needs_human_merge([path], []))
                self.assertTrue(reconcile.needs_human_merge([{"path": path}], []))
        for path in (
            "tools/kovan/board-reconcile.py",
            "sub/AGENTS.md",
            ".github/workflows-other/ci.yml",
            "docs/readme.md",
        ):
            with self.subTest(normal_path=path):
                self.assertFalse(reconcile.needs_human_merge([path], ["risk:medium"]))
        self.assertTrue(reconcile.needs_human_merge(["tools/kovan/board-reconcile.py"], ["risk:critical"]))
        self.assertTrue(reconcile.needs_human_merge([], [{"name": "risk:critical"}]))

    def test_reviewed_head_gate_in_owner_action(self):
        pr = self.prs[1]
        for body in (
            "## Owner action\nReviewed head: abcdef1\n",
            f"## Owner action\n**Reviewed head:** `{HEAD_OID}`\n",
            "## Owner action\n- Reviewed head: ABCDEF1234 (verified)\n",
        ):
            with self.subTest(valid_body=body):
                pr["body"] = body
                self.assertEqual(reconcile.human_step(pr), "Merge")
        for body in (
            "",
            "## Owner action\nReviewed head: [head SHA, 7+ characters]\n",
            "## Owner action\nReviewed head: abcdef\n",
            "## Owner action\nReviewed head: 1234567\n",
            "## Summary\nReviewed head: abcdef1\n",
            "## Owner action\n<!-- Reviewed head: abcdef1 -->\n",
        ):
            with self.subTest(invalid_body=body):
                pr["body"] = body
                self.assertIsNone(reconcile.human_step(pr))

    def test_rule_file_pr_uses_review_commit_and_required_checks(self):
        pr = self.prs[1]
        self.assertEqual(reconcile.plan(self.board, [pr], []), [
            ("ADD", "yesvus/ops#12", "P2", ""),
            ("MOVE", "yesvus/ops#12", "P2", "In review"),
            ("ASSIGN", "yesvus/ops#12", "P2", "yesvus"),
            ("FIELD", "yesvus/ops#12", "P2", "Merge"),
            ("MOVE", "yesvus/ops#12", "P2", "Waiting Human"),
        ])
        pr["checks"][0].update(status="IN_PROGRESS", conclusion=None)
        self.assertEqual(reconcile.plan(self.board, [pr], []), [
            ("ADD", "yesvus/ops#12", "P2", ""),
            ("MOVE", "yesvus/ops#12", "P2", "In review"),
        ])

    def test_rule_file_pr_with_stale_reviewed_head_stays_in_review(self):
        pr = self.prs[1]
        self.board["cards"]["P2"] = dict(status="In review", isArchived=False)
        self.assertEqual(reconcile.human_step(pr), "Merge")
        pr["body"] = "## Owner action\nReviewed head: 1234567\n"
        self.assertEqual(reconcile.plan(self.board, [pr], []), [])

    def test_before_merge_action_waits_until_done_on_current_head(self):
        pr = self.prs[7]
        body = "## Owner action\nReviewed head: abcdef1\nOwner action: before merge: Confirm scope"
        for suffix, waits in (
            ("", True),
            (" (done on 1234567)", True),
            (f" (done on {HEAD_OID})", False),
            (" (done on ABCDEF1)", False),
            (f" and after merge: Notify team (done on {HEAD_OID})", True),
        ):
            with self.subTest(suffix=suffix):
                pr["body"] = body + suffix
                actions = reconcile.plan(self.board, [pr], [])
                expected = [
                    ("ASSIGN", "yesvus/ops#18", "P8", "yesvus"),
                    ("FIELD", "yesvus/ops#18", "P8", "Merge"),
                    ("MOVE", "yesvus/ops#18", "P8", "Waiting Human"),
                ] if waits else []
                self.assertEqual(actions, expected)

    def test_before_merge_action_label_forms(self):
        pr = self.prs[7]
        for line in (
            "- [ ] **before merge:** Confirm scope",
            "- Owner action: **before merge:** x",
            "- `before merge:` x",
            "__before merge:__ x",
            "- Owner action: before merge: Owner merges the rule-file change",
        ):
            for done in (False, True):
                with self.subTest(line=line, done=done):
                    suffix = f" (done on {HEAD_OID})" if done else ""
                    pr["body"] = f"## Owner action\nReviewed head: abcdef1\n{line}{suffix}"
                    self.assertEqual(reconcile.human_step(pr), None if done else "Merge")

    def test_pending_check_run_and_normal_pr_stay_in_review(self):
        pr = self.prs[1]
        pr["checks"] = [{"isRequired": True, "status": "IN_PROGRESS", "conclusion": None}]
        self.assertIsNone(reconcile.human_step(pr))
        pr["checks"] = [{"isRequired": True, "status": "COMPLETED", "conclusion": "SUCCESS"}]
        pr["files"] = [{"path": "tools/kovan/board-reconcile.py"}]
        self.assertIsNone(reconcile.human_step(pr))

    def test_waiting_human_moves_back_to_in_review_after_new_push_and_unassigns(self):
        pr = self.prs[2]
        self.board["cards"]["P3"]["status"] = "Waiting Human"
        self.board["cards"]["P3"]["human_step"] = "Decision"
        self.assertEqual(reconcile.plan(self.board, [pr], []), [])

        # A new push invalidates the Titiz review.
        pr["headRefOid"] = "1111111234567890abcdef1234567890abcdef12"
        actions = reconcile.plan(self.board, [pr], [])
        self.assertEqual(actions, [
            ("MOVE", "yesvus/ops#13", "P3", "In review"),
            ("UNASSIGN", "yesvus/ops#13", "P3", "yesvus"),
        ])

    def test_waiting_human_moves_back_on_failing_check_or_draft_conversion(self):
        pr = self.prs[2]
        self.board["cards"]["P3"]["status"] = "Waiting Human"
        self.board["cards"]["P3"]["human_step"] = "Decision"
        pr["checks"] = [{"isRequired": True, "status": "QUEUED", "conclusion": None}]
        self.assertEqual(reconcile.plan(self.board, [pr], []), [
            ("MOVE", "yesvus/ops#13", "P3", "In review"),
            ("UNASSIGN", "yesvus/ops#13", "P3", "yesvus"),
        ])
        pr["checks"] = [{"isRequired": True, "status": "COMPLETED", "conclusion": "SUCCESS"}]
        pr["isDraft"] = True
        self.assertEqual(reconcile.plan(self.board, [pr], []), [
            ("MOVE", "yesvus/ops#13", "P3", "In progress"),
            ("UNASSIGN", "yesvus/ops#13", "P3", "yesvus"),
        ])

    def test_open_pr_updates_retained_issue_card(self):
        issue = self.issues[0]
        draft = dict(self.prs[4], closing=[issue])
        ready = dict(self.prs[3], body="Refs #1")
        self.board["cards"]["P5"]["status"] = "In progress"
        for current, prs, expected in (
            ("In review", [draft], [("MOVE", "yesvus/ops#1", "I1", "In progress")]),
            ("In progress", [draft], []),
            ("In progress", [ready], [("MOVE", "yesvus/ops#1", "I1", "In review")]),
            ("In progress", [ready, draft], [("MOVE", "yesvus/ops#1", "I1", "In review")]),
        ):
            with self.subTest(current=current, prs=[pr["id"] for pr in prs]):
                self.board["cards"]["I1"]["status"] = current
                self.assertEqual(reconcile.plan(self.board, prs, [issue]), expected)

    def test_closed_issue_without_linked_pr_moves_to_done(self):
        fields = [dict(field, name=name) for name, field in self.board["fields"].items()]
        issue = dict(self.issues[0], issueState="CLOSED")
        item = dict(id="card-I1", content=issue, isArchived=False,
                    status={"name": "Todo"}, step=None)
        metadata = {"user": {"id": "owner", "projectV2": {"id": "project"}}}
        with (patch.object(reconcile, "graphql", return_value=metadata),
              patch.object(reconcile, "connection", side_effect=[fields, [item]])):
            board, issues = reconcile.fetch_board()
        self.assertEqual(reconcile.plan(board, [], issues), [
            ("MOVE", "yesvus/ops#1", "I1", "Done"),
        ])

    def test_finished_pr_updates_retained_issue_card(self):
        fields = [dict(field, name=name) for name, field in self.board["fields"].items()]
        for pr_state, issue_state, expected in (
            ("MERGED", "OPEN", "Backlog"),
            ("MERGED", "CLOSED", "Done"),
            ("CLOSED", "OPEN", "Todo"),
        ):
            with self.subTest(pr_state=pr_state, issue_state=issue_state):
                issue = dict(self.issues[0], issueState=issue_state)
                pr = dict(self.prs[4], state=pr_state, body="Refs #1", assignees={"nodes": []})
                items = [
                    dict(id=f"card-{content['id']}", content=content, isArchived=False,
                         status={"name": "In review"}, step=None)
                    for content in (issue, pr)
                ]

                def read(_, __, ___, field, selection):
                    if field == "fields":
                        return fields
                    if field == "items":
                        self.assertIn("issueState: state", selection)
                        self.assertIn("state body", selection)
                        return items
                    self.assertEqual(field, "closingIssuesReferences")
                    return []

                metadata = {"user": {"id": "owner", "projectV2": {"id": "project"}}}
                with (patch.object(reconcile, "graphql", return_value=metadata),
                      patch.object(reconcile, "connection", side_effect=read) as connection):
                    board, issues = reconcile.fetch_board()
                    prs = reconcile.fetch_prs(board, [])
                self.assertEqual(connection.call_count, 3)
                connection.assert_called_with("yesvus/ops#15 closing issues", "P5",
                                              "PullRequest", "closingIssuesReferences",
                                              reconcile.IDENTITY)
                issue_move = ("MOVE", "yesvus/ops#1", "I1", expected)
                pr_move = ("MOVE", "yesvus/ops#15", "P5", "Done")
                self.assertEqual(reconcile.plan(board, prs, issues), [issue_move, pr_move])
                open_pr = dict(self.prs[4], state="OPEN", body="Refs #1", assignees=[])
                open_pr.update(id="replacement", number=25)
                self.assertEqual(reconcile.plan(board, [*prs, open_pr], issues), [
                    ("ADD", "yesvus/ops#25", "replacement", ""),
                    ("MOVE", "yesvus/ops#25", "replacement", "In progress"),
                    ("MOVE", "yesvus/ops#1", "I1", "Done" if issue_state == "CLOSED" else "In progress"),
                    pr_move,
                ])

    def test_merged_and_closed_pr_cards_move_to_done_and_unassign(self):
        self.board["cards"]["P9"] = {
            "id": "card-P9", "target": "yesvus/ops#19", "isArchived": False,
            "status": "Waiting Human", "human_step": "Merge", "assignees": ["yesvus"], "state": "MERGED",
        }
        self.board["cards"]["P10"] = {
            "id": "card-P10", "target": "yesvus/ops#20", "isArchived": False,
            "status": "In review", "human_step": None, "assignees": [], "state": "CLOSED",
        }
        self.board["cards"]["P11"] = {
            "id": "card-P11", "target": "yesvus/ops#21", "isArchived": False,
            "status": "Done", "human_step": None, "assignees": [], "state": "MERGED",
        }
        self.board["cards"]["P12"] = {
            "id": "card-P12", "target": "yesvus/ops#22", "isArchived": True,
            "status": "Waiting Human", "human_step": "Merge", "assignees": ["yesvus"], "state": "MERGED",
        }
        actions = reconcile.plan(self.board, [], [])
        self.assertEqual(actions, [
            ("MOVE", "yesvus/ops#19", "P9", "Done"),
            ("UNASSIGN", "yesvus/ops#19", "P9", "yesvus"),
            ("MOVE", "yesvus/ops#20", "P10", "Done"),
        ])
        now = datetime(2026, 12, 5, 5, tzinfo=timezone.utc)
        report_lines = list(reconcile.report(self.board, [], [], actions, now))
        self.assertEqual(report_lines[0], "Waiting Human count: 1")

    def test_apply_unassigns_and_replan_is_idempotent(self):
        pr = self.prs[2]
        self.board["cards"]["P3"]["status"] = "Waiting Human"
        self.board["cards"]["P3"]["human_step"] = "Decision"
        pr["headRefOid"] = "2222222234567890abcdef1234567890abcdef12"
        actions = reconcile.plan(self.board, [pr], [])
        self.assertEqual(actions, [
            ("MOVE", "yesvus/ops#13", "P3", "In review"),
            ("UNASSIGN", "yesvus/ops#13", "P3", "yesvus"),
        ])
        mutations = []

        def write(_, query, *, input):
            mutations.append((query, input))
            if "removeAssigneesFromAssignable" in query:
                pr["assignees"] = []
                self.board["cards"]["P3"]["assignees"] = []
                return {"removeAssigneesFromAssignable": {"assignable": {"__typename": "PullRequest"}}}
            self.board["cards"]["P3"]["status"] = "In review"
            return {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": "card-P3"}}}

        with patch.object(reconcile, "graphql", side_effect=write):
            reconcile.apply(self.board, actions)
        self.assertTrue(any("removeAssigneesFromAssignable" in q for q, _ in mutations))
        self.assertEqual(reconcile.plan(self.board, [pr], []), [])

    def test_fetch_prs_fetches_reviews_for_waiting_human_cards(self):
        self.board["cards"]["P3"]["status"] = "Waiting Human"
        raw_pr = {
            "id": "P3", "number": 13, "repository": {"nameWithOwner": "yesvus/ops"},
            "isDraft": False, "body": "## Owner action\nReviewed head: abcdef1\n",
            "createdAt": "2026-12-05T05:00:00Z", "updatedAt": "2026-12-05T05:00:00Z",
            "headRefOid": HEAD_OID, "mergeStateStatus": "CLEAN",
            "assignees": {"nodes": [{"login": "yesvus"}]},
            "labels": {"nodes": [{"name": "risk:critical"}], "pageInfo": {"hasNextPage": False}},
            "commits": {"nodes": [{"commit": {"oid": HEAD_OID, "committedDate": "2026-12-05T05:00:00Z",
                                              "statusCheckRollup": None}}]},
        }

        def read(_, __, ___, field, *args):
            return [raw_pr] if field == "pullRequests" else []

        with (patch.object(reconcile, "graphql", return_value={"repository": {"id": "ops"}}),
              patch.object(reconcile, "connection", side_effect=read),
              patch.object(reconcile, "fetch_review") as fetch_review):
            reconcile.fetch_prs(self.board, ["ops"])
        fetch_review.assert_called_once()

    def test_birtedcom_and_kovan_are_core_repos_and_add_missing_prs(self):
        self.assertIn("birtedcom", reconcile.CORE_REPOS)
        self.assertIn("kovan", reconcile.CORE_REPOS)
        birtedcom_issue = {"id": "I-birtedcom-1", "number": 1, "repository": {"nameWithOwner": "yesvus/birtedcom"}}
        kovan_issue = {"id": "I-kovan-1", "number": 1, "repository": {"nameWithOwner": "yesvus/kovan"}}
        self.assertTrue(reconcile.is_core_issue(birtedcom_issue))
        self.assertTrue(reconcile.is_core_issue(kovan_issue))

        ready = dict(self.prs[4], id="P-birtedcom-1049", number=1049,
                     repository={"nameWithOwner": "yesvus/birtedcom"}, isDraft=False)
        draft = dict(self.prs[4], id="P-kovan-17", number=17,
                     repository={"nameWithOwner": "yesvus/kovan"}, isDraft=True)
        self.assertEqual(reconcile.plan(self.board, [ready, draft], []), [
            ("ADD", "yesvus/birtedcom#1049", "P-birtedcom-1049", ""),
            ("MOVE", "yesvus/birtedcom#1049", "P-birtedcom-1049", "In review"),
            ("ADD", "yesvus/kovan#17", "P-kovan-17", ""),
            ("MOVE", "yesvus/kovan#17", "P-kovan-17", "In progress"),
        ])

    def test_dry_run_fetches_and_adds_birtedcom_and_kovan_prs(self):
        ready_raw = dict(
            self.prs[4], id="P-birtedcom-1049", number=1049,
            repository={"nameWithOwner": "yesvus/birtedcom"}, isDraft=False,
            createdAt="2026-12-05T05:00:00Z", assignees={"nodes": []},
            labels={"nodes": [], "pageInfo": {"hasNextPage": False}},
            commits={"nodes": [{"commit": {"oid": HEAD_OID, "committedDate": "2026-12-05T05:00:00Z",
                                              "statusCheckRollup": None}}]},
        )
        draft_raw = dict(
            self.prs[4], id="P-kovan-17", number=17,
            repository={"nameWithOwner": "yesvus/kovan"}, isDraft=True,
            createdAt="2026-12-05T05:00:00Z", assignees={"nodes": []},
            labels={"nodes": [], "pageInfo": {"hasNextPage": False}},
            commits={"nodes": [{"commit": {"oid": HEAD_OID, "committedDate": "2026-12-05T05:00:00Z",
                                              "statusCheckRollup": None}}]},
        )
        prs_by_repo = {"birtedcom": [ready_raw], "kovan": [draft_raw]}

        def read(cmd, *, input=None, **kwargs):
            request = json.loads(input)
            query = request["query"].strip()
            if "projectV2(number: 5)" in query:
                data = {"user": {"id": "owner", "projectV2": {"id": "project"}}}
            elif "repositoryOwner(login:" in query:
                data = {"repositoryOwner": {"repositories": {
                    "nodes": [dict(name=name, isArchived=False) for name in reconcile.CORE_REPOS],
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }}}
            elif "repository(owner:" in query:
                data = {"repository": {"id": request["variables"]["name"]}}
            else:
                fields = {
                    "fields": [dict(field, name=name) for name, field in self.board["fields"].items()],
                    "items": [],
                    "pullRequests": prs_by_repo.get(request["variables"]["id"], []),
                    "closingIssuesReferences": [],
                }
                field = next(name for name in fields if f"{name}(first:" in query)
                data = {"node": {field: {"nodes": fields[field], "pageInfo": {"hasNextPage": False}}}}
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"data": data}), "")

        output = io.StringIO()
        with (patch.object(reconcile.subprocess, "run", side_effect=read),
              patch.object(reconcile, "fetch_review"),
              redirect_stdout(output)):
            self.assertEqual(reconcile.main(["--dry-run"]), 0)
        lines = output.getvalue().splitlines()
        self.assertEqual(lines[:4], [
            "ADD yesvus/birtedcom#1049",
            "MOVE yesvus/birtedcom#1049 In review",
            "ADD yesvus/kovan#17",
            "MOVE yesvus/kovan#17 In progress",
        ])
