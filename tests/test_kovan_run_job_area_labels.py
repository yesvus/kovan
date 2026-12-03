"""Exercise Kovan area-label copying and risk-floor labeling without GitHub or provider access."""

if __package__:
    from .test_kovan_run_job import AREA_LABELS, PR, KovanRunJobMixin
else:
    from test_kovan_run_job import AREA_LABELS, PR, KovanRunJobMixin


class KovanRunJobAreaLabelsTest(KovanRunJobMixin):
    def test_copies_issue_area_labels_to_the_pr(self):
        result, row, *_ = self.run_job("success", installed=True, pr_label_writes=AREA_LABELS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        posts = [
            call for call in self.last_calls
            if call[:3] == ["gh", "api", "-X"] and call[4] == "repos/yesvus/ops/issues/42/labels"
        ]
        self.assertEqual(posts, [[
            "gh", "api", "-X", "POST", "repos/yesvus/ops/issues/42/labels",
            "-f", "labels[]=area:agents", "-f", "labels[]=area:ci",
            "-f", "labels[]=risk:medium",
        ]])

    def test_skips_area_labels_when_issue_has_none(self):
        result, row, _, status_writes, _ = self.run_job("no_area_labels")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        posts = [
            call for call in self.last_calls
            if call[:3] == ["gh", "api", "-X"] and call[4] == "repos/yesvus/ops/issues/42/labels"
        ]
        self.assertEqual(posts, [[
            "gh", "api", "-X", "POST", "repos/yesvus/ops/issues/42/labels",
            "-f", "labels[]=risk:medium",
        ]])
        self.assertIn("WARN issue has no area label", self.last_status)
        self.assertEqual(status_writes, ["In progress", "In review"])

    def test_drops_area_labels_that_fail_the_naming_rule(self):
        result, row, *_ = self.run_job("area_dropped", pr_label_writes=("area:kovan",))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertIn(
            "WARN dropped area label with unsupported characters: area:CI", self.last_status)
        posts = [
            call for call in self.last_calls
            if call[:3] == ["gh", "api", "-X"] and call[4] == "repos/yesvus/ops/issues/42/labels"
        ]
        self.assertEqual(posts, [[
            "gh", "api", "-X", "POST", "repos/yesvus/ops/issues/42/labels",
            "-f", "labels[]=area:kovan", "-f", "labels[]=risk:medium",
        ]])

    def test_all_area_labels_dropped_warns_no_valid_label(self):
        result, row, *_ = self.run_job("area_dropped_all")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        posts = [
            call for call in self.last_calls
            if call[:3] == ["gh", "api", "-X"] and call[4] == "repos/yesvus/ops/issues/42/labels"
        ]
        self.assertEqual(posts, [[
            "gh", "api", "-X", "POST", "repos/yesvus/ops/issues/42/labels",
            "-f", "labels[]=risk:medium",
        ]])
        self.assertIn("WARN no valid area label to copy", self.last_status)

    def test_area_label_copy_failures_only_warn(self):
        for case, pr_labels in (("area_lookup_failed", ()), ("area_add_failed", AREA_LABELS)):
            with self.subTest(case=case):
                result, row, _, _, _ = self.run_job(case, pr_label_writes=pr_labels)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
                self.assertIn("WARN area label copy failed", self.last_status)
