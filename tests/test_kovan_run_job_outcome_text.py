"""Outcome comments must not publish worker text (#2170)."""

import unittest

if __package__:
    from .test_kovan_run_job import KovanRunJobMixin
else:
    from test_kovan_run_job import KovanRunJobMixin

MARKER = "WORKER-SECRET-MARKER"


class KovanRunJobOutcomeTextTest(KovanRunJobMixin):
    def test_no_commit_report_withholds_the_worker_summary(self):
        result, row, comments, status_writes, pr_attempts = self.run_job("summary_marker")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "no_change", "stage": "no_commit", "pr": None})
        self.assertEqual((len(comments), status_writes, pr_attempts),
                         (1, ["In progress", "Backlog"], 0))
        self.assertNotIn(MARKER, comments[0])
        self.assertIn("is not posted here", comments[0])

    def test_failure_report_withholds_the_log_excerpt(self):
        result, row, comments, status_writes, pr_attempts = self.run_job("author")
        self.assertEqual(result.returncode, 17, result.stderr)
        self.assertEqual(row, {"outcome": "failed", "stage": "author", "pr": None})
        self.assertEqual((len(comments), status_writes, pr_attempts),
                         (1, ["In progress", "Backlog"], 0))
        self.assertNotIn(MARKER, comments[0])
        self.assertIn("is not posted here", comments[0])


if __name__ == "__main__":
    unittest.main()
