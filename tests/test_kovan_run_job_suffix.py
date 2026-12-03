"""Exercise same-day Kovan branch suffix selection and collisions."""

if __package__:
    from .test_kovan_run_job import AREA_LABELS, PR, KovanRunJobMixin
else:
    from test_kovan_run_job import AREA_LABELS, PR, KovanRunJobMixin


class KovanRunJobSuffixTest(KovanRunJobMixin):
    def assert_suffix(self, case, suffix):
        result, row, comments, status_writes, pr_attempts = self.run_job(case, pr_label_writes=AREA_LABELS)
        branch = f"day/2045-20261127-{suffix}"
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertEqual(
            (comments, status_writes, pr_attempts),
            ([f"Branch for job job1 is {branch} (auto suffix)."], ["In progress", "In review"], 1),
        )
        self.assertEqual(self.suffix_head, f"refs/heads/{branch}")
        self.assertIn(branch, self.suffix_prompt)
        self.assertTrue(any(
            call[0] == "git" and "push" in call and f"HEAD:refs/heads/{branch}" in call
            for call in self.last_calls
        ))
        self.assertTrue(any(
            call[:3] == ["gh", "pr", "create"]
            and "--head" in call
            and call[call.index("--head") + 1] == branch
            for call in self.last_calls
        ))
        self.assertEqual(self.suffix_pushed, 0)
        suffix_events = [line for line in self.suffix_events if f"branch {branch} (auto suffix)" in line]
        self.assertEqual(len(suffix_events), 1)

    def test_auto_suffix_picks_s2_when_unsuffixed_branch_exists(self):
        self.assert_suffix("auto_suffix_s2", "s2")

    def test_auto_suffix_picks_s2_when_unsuffixed_branch_exists_only_on_origin(self):
        self.assert_suffix("auto_suffix_origin_only", "s2")

    def test_auto_suffix_skips_taken_s2_local_and_origin_to_s3(self):
        for case in ("auto_suffix_s3_local", "auto_suffix_s3_origin"):
            with self.subTest(case=case):
                self.assert_suffix(case, "s3")

    def test_explicit_suffix_collision_refuses_setup(self):
        result, row, comments, status_writes, pr_attempts = self.run_job(
            "setup_explicit_suffix_collision", branch_suffix="s2",
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})
        self.assertEqual((len(comments), status_writes, pr_attempts), (1, ["In progress"], 0))
        self.assertNotIn("The branch is already in use.", comments[0])
        self.assertIn("is not posted here", comments[0])

    def test_ls_remote_error_fails_setup_without_running_worker(self):
        result, row, comments, status_writes, pr_attempts = self.run_job("setup_ls_remote_error")
        self.assertEqual(result.returncode, 128, result.stderr)
        self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})
        self.assertEqual((len(comments), status_writes, pr_attempts), (1, ["In progress"], 0))
        self.assertNotIn("Origin unreachable", comments[0])
        self.assertIn("is not posted here", comments[0])

    def test_setup_collisions_preserve_existing_state(self):
        for case, message in (
            ("setup_existing_path", "The job id"),
            ("setup_existing_branch", "The branch"),
            ("setup_registered", "The job id"),
        ):
            with self.subTest(case=case):
                result, row, comments, status_writes, pr_attempts = self.run_job(case)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})
                self.assertEqual((len(comments), status_writes, pr_attempts), (1, ["In progress"], 0))
                self.assertNotIn(f"{message} is already in use.", comments[0])
                self.assertIn("is not posted here", comments[0])

    def test_same_batch_retry_preserves_active_claim(self):
        result, row, comments, status_writes, pr_attempts = self.run_job(
            "setup_existing_path", same_batch_claim=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})
        self.assertEqual((len(comments), status_writes, pr_attempts), (1, [], 0))
        self.assertNotIn("The job id is already in use.", comments[0])
        self.assertIn("is not posted here", comments[0])

    def test_same_batch_collision_with_bad_push_url_preserves_claim(self):
        result, row, comments, status_writes, pr_attempts = self.run_job(
            "setup_existing_path", same_batch_claim=True, bad_push_url=True,
        )
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})
        self.assertEqual((len(comments), status_writes, pr_attempts), (1, [], 0))
        self.assertNotIn("The job id is already in use.", comments[0])
        self.assertIn("is not posted here", comments[0])

    def test_ls_remote_timeout_keeps_claim_without_running_worker(self):
        result, row, comments, status_writes, pr_attempts = self.run_job("setup_ls_remote_timeout")
        self.assertEqual(result.returncode, 124, result.stderr)
        self.assertEqual(row, {"outcome": "failed", "stage": "setup", "pr": None})
        self.assertEqual((len(comments), status_writes, pr_attempts), (1, ["In progress"], 0))
        self.assertNotIn("Timed out checking", comments[0])
        self.assertIn("is not posted here", comments[0])
