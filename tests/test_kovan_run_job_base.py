"""Exercise Kovan stacked PR base selection with a local Git origin."""

if __package__:
    from .test_kovan_run_job import AREA_LABELS, PR, STUB, KovanRunJobMixin
else:
    from test_kovan_run_job import AREA_LABELS, PR, STUB, KovanRunJobMixin


PULLS_ROUTE = '''
    elif args[:4] == ["api", "-X", "GET", "repos/yesvus/ops/pulls"]:
        import subprocess

        assert args[4:] == ["-f", "state=open", "-f", "head=yesvus:feature/parent", "-F", "per_page=100"]
        if case == "stacked_api_failure":
            sys.exit(17)
        git = [os.environ["REAL_GIT"], "-C", os.environ["TEST_REPO"]]
        parent_ref = "refs/remotes/origin/feature/parent"
        parent = subprocess.check_output([*git, "rev-parse", parent_ref], text=True).strip()
        if case == "stacked_pin":
            subprocess.run([*git, "update-ref", parent_ref, parent + "^"], check=True)
        head = {
            "ref": "feature/parent",
            "sha": "0" * 40 if case == "stacked_moved" else parent,
            "repo": {"full_name": "fork/ops" if case == "stacked_fork" else "yesvus/ops"},
        }
        print(json.dumps([] if case == "stacked_no_parent_pr" else [{"head": head}]))
'''


class KovanRunJobBaseTest(KovanRunJobMixin):
    gh_stub = STUB.replace('    elif args[-1] == ".status.name // empty":',
                           PULLS_ROUTE + '    elif args[-1] == ".status.name // empty":')

    def test_stacked_base(self):
        result, row, *_ = self.run_job(
            "stacked_base", requested_base="feature/parent", pr_label_writes=AREA_LABELS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertEqual(
            self.last_pr_body,
            "## Issue\n\nCloses #2045\n\n\nStacked on feature/parent. Retarget to main after the "
            "parent merges; the issue closes when this PR reaches main.\n",
        )

    def test_stacked_base_uses_non_main_default_branch(self):
        result, row, *_ = self.run_job(
            "stacked_base", requested_base="feature/parent", default_branch="trunk",
            pr_label_writes=AREA_LABELS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertIn("Retarget to trunk after the parent merges", self.last_pr_body)
        self.assertIn("the issue closes when this PR reaches trunk.", self.last_pr_body)

    def test_missing_keyword_closes_issue_for_stacked_job(self):
        result, row, *_ = self.run_job(
            "stacked_no_keyword", requested_base="feature/parent", pr_label_writes=AREA_LABELS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertIn("Closes #2045", self.last_pr_body)
        self.assertNotIn("Refs #2045", self.last_pr_body)
        self.assertIn("Stacked on feature/parent. Retarget to main after the parent merges; the issue closes when this PR reaches main.",
                      self.last_pr_body)

    def test_missing_keyword_keeps_refs_for_unstacked_job(self):
        result, row, *_ = self.run_job("success", pr_label_writes=AREA_LABELS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertIn("Refs #2045", self.last_pr_body)
        self.assertNotIn("Closes #2045", self.last_pr_body)

    def test_refs_only_body_gets_closing_keyword_for_stacked_job(self):
        result, row, *_ = self.run_job(
            "stacked_refs", requested_base="feature/parent", pr_label_writes=AREA_LABELS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertIn("Closes #2045", self.last_pr_body.splitlines())

    def test_worktree_starts_at_pinned_commit_after_tracking_ref_moves(self):
        result, row, *_ = self.run_job(
            "stacked_pin", requested_base="feature/parent", pr_label_writes=AREA_LABELS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})

    def test_refuses_unverified_parent_before_reading_or_claiming_issue(self):
        branch = "feature/parent"
        for case, reason in (
            ("stacked_no_parent_pr", f"base branch {branch} has no open pull request in yesvus/ops"),
            ("stacked_moved", f"base branch {branch} moved since its pull request head"),
            ("stacked_fork", f"base branch {branch} has no open pull request in yesvus/ops"),
            ("stacked_api_failure", f"could not list pull requests for base branch {branch}"),
        ):
            with self.subTest(case=case):
                result = self.run_job(case, requested_base=branch)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(f"FAIL setup rc=1 {reason}\n", self.last_status)
                github_calls = [call for call in self.last_calls if call[0] == "gh"]
                self.assertEqual(len(github_calls), 1)
                self.assertEqual(github_calls[0][:5], ["gh", "api", "-X", "GET", "repos/yesvus/ops/pulls"])

    def test_explicit_default_base_matches_omitted_base(self):
        for requested_base in (None, "main"):
            with self.subTest(requested_base=requested_base):
                result, row, *_ = self.run_job(
                    "stacked_base", requested_base=requested_base, pr_label_writes=AREA_LABELS,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
                self.assertEqual(self.last_pr_body, "## Issue\n\nCloses #2045\n")

    def test_refuses_unusable_base_before_claim(self):
        for case, base, reason in (
            ("stacked_missing", "feature/missing", "base branch feature/missing is missing from origin"),
            ("stacked_self", "day/2045-20261127-s3", "base branch is the job branch"),
            ("stacked_invalid", "HEAD", "invalid base branch name"),
            ("stacked_invalid", "feature/*", "invalid base branch name"),
        ):
            with self.subTest(base=base):
                self.run_job(case, branch_suffix="s3", requested_base=base)
                self.assertIn(f"FAIL setup rc=1 {reason}", self.last_status)
