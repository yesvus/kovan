"""Exercise the non-broker claim skip for an issue in Triage (#2528)."""

import unittest

if __package__:
    from .test_kovan_run_job import KovanRunJobMixin
else:
    from test_kovan_run_job import KovanRunJobMixin


class KovanRunJobTriageTest(KovanRunJobMixin):
    def test_board_status_triage_skips_without_claim_side_effects(self):
        result, row, comments, status_writes, pr_attempts = self.run_job("triage")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "no_change", "stage": "claim", "pr": None})
        self.assertEqual((comments, status_writes, pr_attempts), ([], [], 0))
        self.assertIn("SKIP triage", self.last_status)
        self.assertFalse(any(call[0] == "codex" for call in self.last_calls), self.last_calls)


if __name__ == "__main__":
    unittest.main()
