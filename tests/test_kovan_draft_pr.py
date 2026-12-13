"""Verify the dispatcher draft lifecycle with local Git and fake GitHub."""

from tests.test_kovan_run_job import KovanRunJobMixin, STUB

DRAFT_GH = '''
if tool == "gh":
    if args[-1].startswith('"# #'):
        print("# #2045 Issue title")
        sys.exit(0)
    if args == ["api", "repos/yesvus/ops/pulls/42", "--jq", ".node_id"]:
        print("pr-node")
        sys.exit(0)
    if args[-1] == 'select(.state == "open") | .node_id':
        print("issue-node")
        sys.exit(0)
    if args[:2] in (["pr", "edit"], ["pr", "close"], ["pr", "view"], ["pr", "ready"]):
        raise AssertionError(f"forbidden gh pr call: {args}")
    if args[:2] == ["pr", "create"]:
        title = args[args.index("--title") + 1]
        body = Path(args[args.index("--body-file") + 1]).read_text()
        assert "--draft" in args and title == "Issue title"
        assert body == "Initial plan for job `job1`.\\n\\nRefs #2045\\n"
        print("https://github.com/yesvus/ops/pull/42")
        sys.exit(0)
    if args[:4] == ["api", "-X", "PATCH", "repos/yesvus/ops/pulls/42"]:
        if args[4:] == ["-f", "state=closed"]:
            sys.exit(0)
        if case == "pr_patch_failed":
            print("PR update rejected", file=sys.stderr)
            sys.exit(22)
        title = next(a.split("=", 1)[1] for a in args[4:] if a.startswith("title="))
        body_arg = next(a.split("=", 1)[1] for a in args[4:] if a.startswith("body=@"))
        body = Path(body_arg[1:]).read_text()
        assert title == "fix(kovan): test dispatch" and "Refs #2045" in body
        assert "Worker summary" in body
        sys.exit(0)
    if args[:2] == ["api", "graphql"]:
        query = next(a for a in args if a.startswith("query="))
        if "--paginate" in args:
            if os.environ["RESTORE_STATE"] not in {"empty-board", "board-project-error"}:
                print("OPEN|issue-card|project|field|Todo|Todo=todo|In progress=progress|In review=review")
            sys.exit(0)
        if "projectV2(number: 5)" in query:
            if os.environ["RESTORE_STATE"] == "board-project-error":
                print("gh: Resource not accessible by personal access token", file=sys.stderr)
                sys.exit(1)
            print("project|field|Todo=todo|In progress=progress|In review=review")
            sys.exit(0)
        if "addProjectV2ItemById" in query:
            if os.environ["RESTORE_STATE"] in {"board-add-error", "board-lookup-error"}:
                print("gh: Resource not accessible by personal access token", file=sys.stderr)
                sys.exit(1)
            if os.environ["RESTORE_STATE"] == "board-add-exists":
                print("gh: Content already exists in this project", file=sys.stderr)
                sys.exit(1)
            if os.environ["RESTORE_STATE"] == "board-add-exists-json":
                print(json.dumps({"data": {"addProjectV2ItemById": {"item": None}},
                                  "errors": [{"message": "Content already exists in this project"}]}))
                sys.exit(0)
            card = "pr-card" if "content=pr-node" in args else "restored-issue"
            payload = {"addProjectV2ItemById": {"item": {"id": card}}}
        elif "projectItems(first: 100)" in query:
            assert "content=pr-node" in args and "--jq" in args
            if os.environ["RESTORE_STATE"] == "board-lookup-error":
                print("gh: Resource not accessible by personal access token", file=sys.stderr)
                sys.exit(1)
            if os.environ["RESTORE_STATE"] in {"board-add-exists", "board-add-exists-json"}:
                print("pr-card")
            sys.exit(0)
        elif "updateProjectV2ItemFieldValue" in query:
            item = next(a.split("=", 1)[1] for a in args if a.startswith("item="))
            payload = {"updateProjectV2ItemFieldValue": {"projectV2Item": {"id": item}}}
        elif "deleteProjectV2Item" in query:
            item = next(a.split("=", 1)[1] for a in args if a.startswith("item="))
            payload = {"deleteProjectV2Item": {"deletedItemId": item}}
        elif "markPullRequestReadyForReview" in query:
            assert "id=pr-node" in args
            payload = {"markPullRequestReadyForReview": {
                "pullRequest": {"id": "pr-node", "isDraft": False}}}
        else:
            raise AssertionError(args)
        response = {"data": payload}
        if os.environ["RESTORE_STATE"] == "board-error" and "option=progress" in args:
            response["errors"] = [{"message": "fake partial mutation"}]
        print(json.dumps(response))
        sys.exit(0)
'''

DRAFT_WORKER = '''
    assert (job / "pr_number").read_text() == "42\\n"
    if case in {"success", "pr_patch_failed"}:
        Path("worker-change").write_text("worker content")
        (job / "summary.md").write_text("Worker summary\\n")
    if case == "no_commit":
        (job / "summary.md").write_text("No change needed.\\n")
'''


class KovanDraftPRTests(KovanRunJobMixin):
    gh_stub = STUB.replace('if tool == "gh":', DRAFT_GH + '\nif tool == "gh":', 1)
    codex_stub = STUB.replace('    scratch = Path', DRAFT_WORKER + '    scratch = Path', 1)

    @staticmethod
    def prepare_base(repo, git):
        git("config", "user.name", "Test")
        git("config", "user.email", "test@example.invalid")

    def launch(self, case, *, reuse=False, **kwargs):
        def prepare(batch, bin_dir, cmd):
            import subprocess

            # Count actual commits so an initial plan alone cannot pass.
            stub = bin_dir / "git"
            stub.write_text(STUB.replace(
                '    command = args[2]',
                '    command = args[2]\n'
                '    if command == "rev-list":\n'
                '        git = os.environ["REAL_GIT"]\n'
                '        os.execv(git, [git, *options, *args])',
            ))
            if reuse:
                repo = batch.parent / "repo"
                subprocess.run(["git", "-C", repo, "commit", "-q", "--allow-empty", "-m",
                                "chore: initial plan for #2045"], check=True)
                subprocess.run(["git", "-C", repo, "push", "-q", "origin",
                                "HEAD:refs/heads/day/2045-20261127"], check=True)
            return cmd

        return self.run_job(case, wrap_launcher=prepare, **kwargs)

    def call_index(self, *args):
        return next(i for i, call in enumerate(self.last_calls) if all(arg in call for arg in args))

    def test_creates_then_promotes_the_same_pr(self):
        result, row = self.launch("success")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row["outcome"], "pr")
        self.assert_issue_card_retained()
        indices = [
            self.call_index("commit", "chore: initial plan for #2045"),
            self.call_index("pr", "create", "--draft"),
            self.call_index("content=pr-node"),
            self.call_index("item=pr-card", "option=progress"),
            self.call_index("codex"),
            self.call_index("api", "-X", "PATCH", "repos/yesvus/ops/pulls/42"),
            self.call_index("id=pr-node"),
            self.call_index("item=pr-card", "option=review"),
            self.call_index("item=issue-card", "option=review"),
            self.call_index("-X", "DELETE", "repos/yesvus/ops/issues/2045/labels/in-progress"),
        ]
        self.assertEqual(indices, sorted(set(indices)))
        self.assertFalse(any(
            call[:5] == ["gh", "api", "-X", "PATCH", "repos/yesvus/ops/issues/2045"]
            for call in self.last_calls
        ))
        self.assertFalse(any(call[:3] == ["gh", "pr", "edit"] for call in self.last_calls))

    def assert_issue_card_retained(self):
        self.assertFalse(any(
            "deleteProjectV2Item" in call[-1] and "item=issue-card" in call
            for call in self.last_calls
        ))

    def test_worker_failure_and_no_commit_restore_the_existing_issue_card(self):
        for case, rc in (("author", 17), ("no_commit", 0)):
            with self.subTest(case=case):
                result, row = self.launch(case)
                self.assertEqual(result.returncode, rc, result.stderr)
                self.assertEqual(row["outcome"], "failed" if rc else "no_change")
                self.assertLess(
                    self.call_index("api", "-X", "PATCH", "repos/yesvus/ops/pulls/42", "-f", "state=closed"),
                    self.call_index("item=issue-card", "option=todo"),
                )
                removal = next(i for i, call in enumerate(self.last_calls)
                               if "deleteProjectV2Item" in call[-1] and "item=pr-card" in call)
                self.assertLess(self.call_index("item=issue-card", "option=todo"), removal)
                self.assertFalse(any("addProjectV2ItemById" in call[-1] and "content=issue-node" in call
                                     for call in self.last_calls))
                self.assert_issue_card_retained()
                self.call_index("-X", "DELETE", "repos/yesvus/ops/issues/2045/labels/in-progress")
                self.assertFalse(any("id=pr-node" in call for call in self.last_calls))

    def test_fresh_job_does_not_restore_an_issue_that_had_no_card(self):
        result, row = self.launch("author", restore_state="empty-board")
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(row["outcome"], "failed")
        self.assertLess(
            self.call_index("item=pr-card", "option=progress"),
            self.call_index("api", "-X", "PATCH", "repos/yesvus/ops/pulls/42", "-f", "state=closed"),
        )
        self.assertFalse(any("addProjectV2ItemById" in call[-1] and "content=issue-node" in call
                             for call in self.last_calls))

    def test_reused_draft_restores_an_issue_that_had_no_card(self):
        pull = {"number": 42, "title": "Issue title", "draft": True, "node_id": "pr-node",
                "head": {"ref": "day/2045-20261127", "repo": {"full_name": "yesvus/ops"}},
                "base": {"ref": "main"}, "body": "Refs #2045"}
        result, row = self.launch("author", reuse=True, open_pr_pages={"1": [pull]},
                                  restore_state="empty-board")
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(row["outcome"], "failed")
        self.assertFalse(any(call[:3] == ["gh", "pr", "create"] for call in self.last_calls))
        restored = self.call_index("content=issue-node")
        self.assertIn("addProjectV2ItemById", self.last_calls[restored][-1])
        self.assertLess(
            self.call_index("api", "-X", "PATCH", "repos/yesvus/ops/pulls/42", "-f", "state=closed"),
            restored,
        )
        self.assertLess(restored, self.call_index("item=restored-issue", "option=todo"))

    def test_reuses_an_existing_draft_on_the_job_branch(self):
        pull = {"number": 42, "title": "Issue title", "draft": True, "node_id": "pr-node",
                "head": {"ref": "day/2045-20261127", "repo": {"full_name": "yesvus/ops"}},
                "base": {"ref": "main"}, "body": "Refs #2045"}
        result, row = self.launch("success", reuse=True, open_pr_pages={"1": [pull]})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row["outcome"], "pr")
        self.assertFalse(any(call[:3] == ["gh", "pr", "create"] for call in self.last_calls))
        self.call_index("api", "-X", "PATCH", "repos/yesvus/ops/pulls/42")

    def test_reuses_an_initial_plan_when_draft_creation_was_interrupted(self):
        result, row = self.launch("success", reuse=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row["outcome"], "pr")
        self.call_index("pr", "create", "--draft")
        self.assertFalse(any("chore: initial plan for #2045" in call for call in self.last_calls))

    def test_existing_project_card_is_reused_after_duplicate_add(self):
        for state in ("board-add-exists", "board-add-exists-json"):
            with self.subTest(state=state):
                result, row = self.launch("success", restore_state=state)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(row["outcome"], "pr")
                self.assertFalse(any(
                    "WARN failed to prepare Project 5 PR card" in line
                    for line in self.last_status.splitlines()
                ), self.last_status)
                add = next(i for i, call in enumerate(self.last_calls)
                           if "addProjectV2ItemById" in call[-1] and "content=pr-node" in call)
                lookup = next(i for i, call in enumerate(self.last_calls)
                              if "projectItems(first: 100)" in " ".join(call))
                status = self.call_index("item=pr-card", "option=progress")
                self.assertLess(add, lookup)
                self.assertLess(lookup, status)
                self.assertLess(status, self.call_index("item=issue-card", "option=review"))
                self.assert_issue_card_retained()

    def test_failed_add_keeps_issue_card_when_lookup_finds_no_card(self):
        result, row = self.launch("success", restore_state="board-add-error")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row["outcome"], "pr")
        self.assertTrue(any(
            line.endswith("WARN failed to prepare Project 5 PR card (add)")
            for line in self.last_status.splitlines()
        ), self.last_status)
        self.assertTrue(any("projectItems(first: 100)" in " ".join(call)
                            for call in self.last_calls))
        self.assertFalse(any(
            "deleteProjectV2Item" in call[-1] and "item=issue-card" in call
            for call in self.last_calls
        ))

    def test_failed_add_keeps_issue_card_when_lookup_fails(self):
        result, row = self.launch("success", restore_state="board-lookup-error")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row["outcome"], "pr")
        self.assertTrue(any(
            line.endswith("WARN failed to prepare Project 5 PR card (add)")
            for line in self.last_status.splitlines()
        ), self.last_status)
        self.assertTrue(any("projectItems(first: 100)" in " ".join(call)
                            for call in self.last_calls))
        self.assertFalse(any(
            "deleteProjectV2Item" in call[-1] and "item=issue-card" in call
            for call in self.last_calls
        ))

    def test_board_error_does_not_remove_issue_or_fail_job(self):
        result, row = self.launch("success", restore_state="board-error")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row["outcome"], "pr")
        self.call_index("item=issue-card", "option=review")
        self.assert_issue_card_retained()
        self.assertTrue(any(
            line.endswith("WARN failed to prepare Project 5 PR card (status write)")
            for line in self.last_status.splitlines()
        ), self.last_status)
        self.call_index("id=pr-node")

    def test_board_swap_warn_names_each_failing_step(self):
        for state, step in (
            ("board-project-error", "project lookup"),
            ("board-add-error", "add"),
            ("board-error", "status write"),
        ):
            with self.subTest(step=step):
                result, row = self.launch("success", restore_state=state)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(row["outcome"], "pr")
                self.assertTrue(any(
                    line.endswith(f"WARN failed to prepare Project 5 PR card ({step})")
                    for line in self.last_status.splitlines()
                ), self.last_status)
                self.assert_issue_card_retained()
                if state != "board-project-error":
                    self.call_index("item=issue-card", "option=review")

    def test_finish_never_calls_gh_pr_edit_and_fails_stage_pr_on_patch_error(self):
        result, row = self.launch("pr_patch_failed")
        self.assertEqual(result.returncode, 22, result.stderr)
        self.assertEqual(row["outcome"], "failed")
        self.assertEqual(row["stage"], "pr")
        self.assertFalse(any(call[:3] == ["gh", "pr", "edit"] for call in self.last_calls))
        self.call_index("api", "-X", "PATCH", "repos/yesvus/ops/pulls/42", "-f", "state=closed")
