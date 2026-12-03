"""Exercise PR creation and discovery with a stubbed GitHub CLI."""

import json

if __package__:
    from .test_kovan_run_job import AREA_LABELS, PR, KovanRunJobMixin
else:
    from test_kovan_run_job import AREA_LABELS, PR, KovanRunJobMixin


class KovanRunJobPRTest(KovanRunJobMixin):
    def test_pr_title_strips_trailing_issue_suffix(self):
        result, _, _, _, pr_attempts = self.run_job("success", pr_label_writes=AREA_LABELS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(pr_attempts, 1)
        pr_call = next(call for call in self.last_calls if call[:3] == ["gh", "pr", "create"])
        self.assertEqual(pr_call[pr_call.index("--title") + 1], "fix(kovan): test dispatch")

    def test_commits_leftover_changes_without_issue_suffix(self):
        result, _, _, _, pr_attempts = self.run_job("leftover", pr_label_writes=AREA_LABELS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(pr_attempts, 1)
        commits = [call[-1] for call in self.last_calls if "commit" in call]
        self.assertEqual(commits, ["chore: commit remaining worker changes"])

    def test_lists_matching_open_prs_across_pages(self):
        def pull(number, head, body=None, draft=False):
            return dict(number=number, title="Title without issue number",
                        head={"ref": head}, body=body, draft=draft)

        pages = {
            "1": [
                pull(1, "day/2045-20261126"),
                pull(2, "night/2045-20261126-s2", draft=True),
                pull(3, "feature/one", "Summary\n\nCloses #2045."),
                pull(4, "feature/two", "refs: #2045"),
                pull(102, "feature/colon", "Closes: #2045"),
                pull(5, "day/20450-20261126"),
                pull(6, "feature/three", "Refs #20450"),
                *[pull(n, "feature/unrelated") for n in range(8, 101)],
            ],
            "2": [pull(101, "feature/four", "Fixes #2045")],
        }
        result, _, _, _, pr_attempts = self.run_job(
            "success", open_pr_pages=pages, pr_label_writes=AREA_LABELS,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(pr_attempts, 1)
        self.assertFalse(any(call[:3] == ["gh", "pr", "list"] for call in self.last_calls))
        pulls = json.loads(self.last_open_prs)
        self.assertEqual([pr["number"] for pr in pulls], [1, 2, 3, 4, 102, 101])
        self.assertEqual(pulls[1], {
            "number": 2, "title": "Title without issue number",
            "headRefName": "night/2045-20261126-s2", "isDraft": True,
        })

    def test_open_pr_lookup_failure_is_informational(self):
        result, _, _, _, _ = self.run_job("open_pr_failed", pr_label_writes=AREA_LABELS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(["codex"], [call[:1] for call in self.last_calls])
        self.assertEqual(json.loads(self.last_open_prs), [])

    def test_success(self):
        result, row, comments, status_writes, pr_attempts = self.run_job(
            "success", installed=True, pr_label_writes=AREA_LABELS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertEqual((comments, status_writes, pr_attempts), ([], ["In progress", "In review"], 1))

    def test_status_write_failures_allow_pr_creation(self):
        result, row, _, status_writes, pr_attempts = self.run_job(
            "status_writes", label_writes=("POST",), pr_label_writes=AREA_LABELS)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertEqual((status_writes, pr_attempts), (["In progress", "In review"], 1))
