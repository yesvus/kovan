"""Exercise Kovan setup refusals without GitHub or provider access."""

if __package__:
    from .test_kovan_run_job import KovanRunJobMixin
else:
    from test_kovan_run_job import KovanRunJobMixin


class KovanRunJobSetupTest(KovanRunJobMixin):
    def test_refuses_unexpected_push_urls(self):
        for case in ("setup_poisoned", "setup_multiple", "setup_mismatch"):
            with self.subTest(case=case):
                result, row, _, _, pr_attempts = self.run_job(case)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})
                self.assertEqual(pr_attempts, 0)

    def test_refuses_generic_global_credential_helper(self):
        result, row, _, _, pr_attempts = self.run_job("generic_helper")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})
        self.assertEqual(pr_attempts, 0)

    def test_refuses_generic_system_credential_helper(self):
        result, row, _, _, pr_attempts = self.run_job("generic_system_helper")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})
        self.assertEqual(pr_attempts, 0)

    def test_refuses_generic_local_credential_helper(self):
        result, row, _, _, pr_attempts = self.run_job("generic_local_helper")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})
        self.assertEqual(pr_attempts, 0)

    def test_refuses_missing_or_empty_scope_before_claim(self):
        for case in ("missing_scope", "empty_scope"):
            with self.subTest(case=case):
                result, row, *_ = self.run_job(case)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})

    def test_refuses_generic_helper_from_onbranch_include(self):
        result, row, *_ = self.run_job("generic_onbranch_helper")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})

    def test_refuses_generic_helper_from_worktree_config(self):
        result, row, *_ = self.run_job("generic_worktree_helper")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})

    def test_setup_template_failure_cleans_up(self):
        result, row, comments, status_writes, pr_attempts = self.run_job("setup_template")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})
        self.assertEqual((len(comments), status_writes, pr_attempts), (1, ["In progress", "Backlog"], 0))
        self.assertNotIn("review.md", comments[0])
        self.assertIn("is not posted here", comments[0])

    def test_setup_collision_preserves_new_fallback_claim(self):
        result, row, comments, status_writes, pr_attempts = self.run_job(
            "setup_label_collision", label_writes=("POST",),
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})
        self.assertEqual((len(comments), status_writes, pr_attempts), (1, ["In progress"], 0))
        self.assertNotIn("The job id is already in use.", comments[0])
        self.assertIn("is not posted here", comments[0])
