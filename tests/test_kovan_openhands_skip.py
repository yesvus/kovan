"""Exercise the Kovan dispatcher's OpenHands pilot skip."""

from tests.test_kovan_run_job import AREA_LABELS, PR, KovanRunJobMixin


class KovanOpenHandsSkipTest(KovanRunJobMixin):
    def test_pilot_label_skips_before_claim(self):
        result, row, comments, status_writes, pr_attempts = self.run_job("openhands_labeled")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "no_change", "stage": "claim", "pr": None})
        self.assertEqual((comments, status_writes, pr_attempts), ([], [], 0))
        self.assertIn(
            "SKIP issue queued for the OpenHands executor pilot (executor:openhands)",
            self.last_status,
        )
        self.assertFalse(any(call[:3] == ["gh", "api", "-X"] for call in self.last_calls))

    def test_similar_label_still_proceeds(self):
        result, row, _, _, _ = self.run_job("openhands_unlabeled", pr_label_writes=AREA_LABELS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})

    def test_labels_read_failure_skips(self):
        result, row, comments, status_writes, pr_attempts = self.run_job("labels_read_failed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "no_change", "stage": "claim", "pr": None})
        self.assertEqual((comments, status_writes, pr_attempts), ([], [], 0))
        self.assertIn("SKIP issue labels unavailable", self.last_status)
        self.assertFalse(any(call[:3] == ["gh", "api", "-X"] for call in self.last_calls))
