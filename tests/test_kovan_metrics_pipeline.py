"""Offline tests for the Kovan pipeline metrics in the metrics exporter."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
import unittest

from tests.test_kovan_metrics import _write_outcomes, _write_status, metrics


class KovanMetricsPipelineRenderTests(unittest.TestCase):
    def assert_histogram(self, output, metric, labels, buckets, total, count):
        actual = [line for line in output.splitlines() if line.startswith(metric + "_bucket{" + labels)]
        self.assertEqual(actual, [
            f'{metric}_bucket{{{labels},le="{bound}"}} {value}'
            for bound, value in buckets
        ])
        self.assertIn(f"{metric}_sum{{{labels}}} {total}\n", output)
        self.assertIn(f"{metric}_count{{{labels}}} {count}\n", output)
        for suffix in ("bucket", "sum", "count"):
            self.assertIn(f"# TYPE {metric}_{suffix} gauge\n", output)

    def test_pipeline_histograms_and_round_totals(self) -> None:
        repo = "yesvus/ops"
        pr = f"https://github.com/{repo}/pull/1"
        job = dict(
            job="j1", repo=repo, runner="codex", model="m1", outcome="pr", stage="pr",
            started_at="2026-11-27T10:00:00Z", finished_at="2026-11-27T10:01:00Z", pr=pr,
        )
        round_row = dict(
            job="j1", round="fix1", repo=repo, runner="codex", model="m1", pr=pr,
            started_at="2026-11-27T11:00:00Z", finished_at="2026-11-27T11:02:00Z", exit_code=0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day = root / "day-20261127"
            later = root / "day-20261128"
            day.mkdir()
            later.mkdir()
            _write_outcomes(day, [
                dict(job, wall_seconds=30),
                dict(job, job="j2", pr=f"https://github.com/{repo}/pull/2"),
                dict(job, job="bad", pr=None, wall_seconds=-1, finished_at="2026-11-27T09:00:00Z"),
            ])
            _write_outcomes(later, [dict(job, wall_seconds=0)])
            (day / "rounds.jsonl").write_text("\n".join(map(json.dumps, [
                round_row,
                dict(round_row, started_at="2026-11-27T11:10:00Z", finished_at="2026-11-27T11:11:00Z"),
                dict(round_row, round="fix2", finished_at="2026-11-27T11:05:00Z"),
                dict(round_row, round="fix3", finished_at="2026-11-27T11:10:00Z"),
                dict(round_row, round="bad", finished_at="2026-11-27T09:00:00Z"),
            ])) + "\n{bad json\n")
            (day / "events.log").write_text(
                "2026-11-27T11:02:00Z j1 fix1 end rc=0\n"
                "2026-11-27T11:02:01Z j1 fix1 FAIL push rc=1\n"
                "2026-11-27T11:05:00Z j1 fix2 end rc=0\n"
                "2026-11-27T11:05:01Z j1 fix2 no-commit\n"
                "2026-11-27T11:10:00Z j1 fix3 end rc=0\n"
                "2026-11-27T11:10:01Z j1 fix3 pushed commits=1 head=abc\n"
                "2026-11-27T11:11:00Z j1 fix1 end rc=0\n"
            )
            output = metrics.render(root)

        bounds = (30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 14400, 28800, 86400)
        labels = 'repo="yesvus/ops",runner="codex",model="m1"'
        self.assert_histogram(
            output, "kovan_pipeline_executor_duration_seconds", labels + ',outcome="pr"',
            [(30, 2), *((bound, 3) for bound in (*bounds[1:], "+Inf"))], 90, 3,
        )
        for outcome, duration in (("failed", 120), ("unknown", 60), ("no_commit", 300), ("pushed", 600)):
            with self.subTest(outcome=outcome):
                key = f'{labels},outcome="{outcome}"'
                self.assert_histogram(
                    output, "kovan_pipeline_fix_round_duration_seconds", key,
                    [(bound, int(bound >= duration)) for bound in bounds] + [("+Inf", 1)],
                    duration, 1,
                )
                self.assertIn(f"kovan_pipeline_fix_rounds_total{{{key}}} 1\n", output)
        self.assert_histogram(
            output, "kovan_pipeline_fix_rounds_per_pr", labels,
            [(0, 1), (1, 1), (2, 1), (3, 1), (5, 2), (10, 2), ("+Inf", 2)], 4, 2,
        )
        self.assertIn("# TYPE kovan_pipeline_fix_rounds_total gauge\n", output)
        self.assertIn("kovan_metrics_read_errors 3\n", output)
        self.assertIn('kovan_job_duration_seconds_sum{runner="codex",model="m1"} 180\n', output)

    def test_fix_rounds_per_pr_uses_opening_job_executor(self) -> None:
        repo = "yesvus/ops"
        pr1 = f"https://github.com/{repo}/pull/101"
        pr2 = f"https://github.com/{repo}/pull/102"
        pr3 = f"https://github.com/{repo}/pull/103"
        base = dict(
            repo=repo, outcome="pr", stage="pr",
            started_at="2026-12-06T10:00:00Z", finished_at="2026-12-06T10:01:00Z",
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day1 = root / "day-20261206"
            day2 = root / "day-20261207"
            day1.mkdir()
            day2.mkdir()
            _write_outcomes(day1, [
                dict(base, job="j1", runner="agy", model="hydrogen", pr=pr1),
                dict(base, job="j2", runner="deepseek", model="deepseek-v4.1-flash", pr=pr2),
                dict(base, job="j3", runner="", model="", pr=pr3),
            ])
            # Later outcome for the same PR with a different executor must not overwrite the opener.
            _write_outcomes(day2, [
                dict(base, job="j1-rerun", runner="codex", model="later-model", pr=pr1),
            ])
            # Fix rounds run on a different executor than the opening job.
            (day1 / "rounds.jsonl").write_text("\n".join(map(json.dumps, [
                dict(
                    job="j1", round="f1", repo=repo, runner="codex", model="gpt-6.2-sol", pr=pr1,
                    started_at="2026-12-06T11:00:00Z", finished_at="2026-12-06T11:02:00Z", exit_code=0,
                ),
                dict(
                    job="j1", round="f2", repo=repo, runner="codex", model="gpt-6.2-sol", pr=pr1,
                    started_at="2026-12-06T11:10:00Z", finished_at="2026-12-06T11:11:00Z", exit_code=0,
                ),
            ])) + "\n", encoding="utf-8")
            output = metrics.render(root)

        self.assert_histogram(
            output, "kovan_pipeline_fix_rounds_per_pr",
            'repo="yesvus/ops",runner="agy",model="hydrogen"',
            [(0, 0), (1, 0), (2, 1), (3, 1), (5, 1), (10, 1), ("+Inf", 1)], 2, 1,
        )
        self.assert_histogram(
            output, "kovan_pipeline_fix_rounds_per_pr",
            'repo="yesvus/ops",runner="deepseek",model="deepseek-v4.1-flash"',
            [(0, 1), (1, 1), (2, 1), (3, 1), (5, 1), (10, 1), ("+Inf", 1)], 0, 1,
        )
        self.assert_histogram(
            output, "kovan_pipeline_fix_rounds_per_pr",
            'repo="yesvus/ops",runner="unknown",model="unknown"',
            [(0, 1), (1, 1), (2, 1), (3, 1), (5, 1), (10, 1), ("+Inf", 1)], 0, 1,
        )
        self.assertNotIn(
            'kovan_pipeline_fix_rounds_per_pr_count{repo="yesvus/ops",runner="codex"',
            output,
        )
        self.assertIn("kovan_metrics_read_errors 0\n", output)

    def test_fix_rounds_per_pr_picks_earliest_started_at_regardless_of_order(self) -> None:
        repo = "yesvus/ops"
        pr = f"https://github.com/{repo}/pull/201"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day = root / "day-20261206"
            day.mkdir()
            # Rerun record appears before the opener; tie record appears after the opener.
            _write_outcomes(day, [
                dict(
                    job="j1-rerun", repo=repo, runner="codex", model="later-model",
                    outcome="pr", stage="pr", pr=pr,
                    started_at="2026-12-06T12:00:00Z", finished_at="2026-12-06T12:05:00Z",
                ),
                dict(
                    job="j1-opener", repo=repo, runner="agy", model="hydrogen",
                    outcome="pr", stage="pr", pr=pr,
                    started_at="2026-12-06T10:00:00Z", finished_at="2026-12-06T10:05:00Z",
                ),
                dict(
                    job="j1-tie", repo=repo, runner="opencode", model="tie-model",
                    outcome="pr", stage="pr", pr=pr,
                    started_at="2026-12-06T10:00:00Z", finished_at="2026-12-06T10:06:00Z",
                ),
            ])
            (day / "rounds.jsonl").write_text(json.dumps(dict(
                job="j1-opener", round="f1", repo=repo, runner="codex", model="gpt-6.2-sol", pr=pr,
                started_at="2026-12-06T11:00:00Z", finished_at="2026-12-06T11:02:00Z", exit_code=0,
            )) + "\n", encoding="utf-8")
            output = metrics.render(root)

        self.assert_histogram(
            output, "kovan_pipeline_fix_rounds_per_pr",
            'repo="yesvus/ops",runner="agy",model="hydrogen"',
            [(0, 0), (1, 1), (2, 1), (3, 1), (5, 1), (10, 1), ("+Inf", 1)], 1, 1,
        )
        self.assertNotIn(
            'kovan_pipeline_fix_rounds_per_pr_count{repo="yesvus/ops",runner="codex"',
            output,
        )
        self.assertNotIn(
            'kovan_pipeline_fix_rounds_per_pr_count{repo="yesvus/ops",runner="opencode"',
            output,
        )
        self.assertIn("kovan_metrics_read_errors 0\n", output)

    def test_running_jobs_excludes_finished_failed_fix_terminal_and_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day = root / "day-20261207"
            day.mkdir()

            # Finished job -> not running.
            _write_status(day, "finished", [
                "2026-12-07T07:00:00Z finished #1 start author=agy:hydrogen reviewer=none:none",
                "2026-12-07T07:05:00Z finished #1 DONE pr=https://github.com/yesvus/ops/pull/1",
            ])
            # Failed job -> not running.
            _write_status(day, "failed", [
                "2026-12-07T07:00:00Z failed #2 start author=agy:hydrogen reviewer=none:none",
                "2026-12-07T07:03:00Z failed #2 FAIL author rc=1",
            ])
            # Fix round finished with pushed -> not running.
            _write_status(day, "fix_pushed", [
                "2026-12-07T07:00:00Z fix_pushed f1 start runner=agy model=hydrogen branch=day/3",
                "2026-12-07T07:04:00Z fix_pushed f1 pushed commits=1 head=abc123",
            ])
            # Fix round finished with no-commit + trailing WARN -> not running.
            _write_status(day, "fix_nocommit", [
                "2026-12-07T07:00:00Z fix_nocommit f1 start runner=agy model=hydrogen branch=day/4",
                "2026-12-07T07:04:00Z fix_nocommit f1 no-commit",
                "2026-12-07T07:04:01Z fix_nocommit f1 WARN no-commit report failed",
            ])
            # Fix round failed with dirty-worktree -> not running.
            _write_status(day, "fix_dirty", [
                "2026-12-07T07:00:00Z fix_dirty f1 start runner=agy model=hydrogen branch=day/5",
                "2026-12-07T07:04:00Z fix_dirty f1 FAIL worker rc=1",
                "2026-12-07T07:04:01Z fix_dirty f1 dirty-worktree patch=f1.patch",
            ])
            # Abandoned (stale) job -> not running.
            _write_status(day, "abandoned_job", [
                "2026-12-06T01:00:00Z abandoned_job #6 start author=agy:hydrogen reviewer=none:none",
                "2026-12-06T01:00:02Z abandoned_job #6 fetched base=main base_sha=abc",
            ])
            stale_ts = time.time() - metrics.MAX_RUNNING_AGE_SECONDS - 60
            os.utime(day / "abandoned_job" / "status", (stale_ts, stale_ts))
            # Abandoned (stale) fix round -> not running.
            _write_status(day, "abandoned_fix", [
                "2026-12-06T02:00:00Z abandoned_fix f1 start runner=agy model=hydrogen branch=day/7",
            ])
            os.utime(day / "abandoned_fix" / "status", (stale_ts, stale_ts))

            # Live running job -> running (1).
            _write_status(day, "live_job", [
                "2026-12-07T07:20:00Z live_job #8 start author=agy:hydrogen reviewer=none:none",
                "2026-12-07T07:20:02Z live_job #8 fetched base=main base_sha=def",
            ])
            # Live running fix round -> running (2).
            _write_status(day, "live_fix", [
                "2026-12-07T07:21:00Z live_fix f1 fetched head=day/9 head_sha=123",
                "2026-12-07T07:21:01Z live_fix f1 start runner=agy model=hydrogen branch=day/9",
            ])

            output = metrics.render(root)

        self.assertIn("kovan_jobs_running 2\n", output)
        self.assertIn("kovan_metrics_read_errors 0\n", output)


class KovanFetchPRTimelineTests(unittest.TestCase):
    def fetch_timeline(self, *, check_runs=(), reviews=(), required_checks=""):
        script = Path(__file__).resolve().parents[1] / "tools/kovan/fetch-pr-timeline.sh"
        repo = "repos/example/project"
        responses = {
            f"{repo}/pulls/1": {
                "number": 1, "head": {"sha": "current"}, "user": {"login": "author"},
                "merged_at": "2026-11-27T11:00:00Z", "merge_commit_sha": "merge",
            },
            f"{repo}/commits/current/check-runs?per_page=100": [{"check_runs": list(check_runs)}],
            f"{repo}/pulls/1/reviews?per_page=100": [list(reviews)],
            f"{repo}/issues/1/events?per_page=100": [[]],
        }
        with tempfile.TemporaryDirectory() as tmp:
            gh = Path(tmp) / "gh"
            gh.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"responses = {responses!r}\n"
                "assert sys.argv[1] == 'api'\n"
                "print(json.dumps(responses[sys.argv[-1]]))\n",
                encoding="utf-8",
            )
            gh.chmod(0o755)
            env = dict(os.environ, PATH=f"{tmp}{os.pathsep}{os.environ['PATH']}")
            if required_checks is None:
                env.pop("KOVAN_REQUIRED_CHECKS", None)
            else:
                env["KOVAN_REQUIRED_CHECKS"] = required_checks
            result = subprocess.run(
                ["bash", str(script), "--repo", "example/project", "1"],
                env=env,
                capture_output=True,
                check=True,
                text=True,
            )
        entry, = json.loads(result.stdout)["prs"]
        if not required_checks:
            self.assertEqual(len(result.stderr.splitlines()), 1)
            self.assertIn("Warning: KOVAN_REQUIRED_CHECKS", result.stderr)
        else:
            self.assertEqual(result.stderr, "")
        return entry

    def test_only_required_checks_determine_completion(self):
        def completed(name, minute):
            return dict(name=name, status="completed", completed_at=f"2026-11-27T10:{minute}:00Z")

        required = [completed("unit tests", "10"), completed("lint", "20")]
        for optional in (completed("optional", "30"), dict(name="optional", status="in_progress")):
            with self.subTest(optional=optional):
                entry = self.fetch_timeline(
                    check_runs=[*required, optional], required_checks="unit tests; lint",
                )
                self.assertEqual(entry["checks_completed_at"], "2026-11-27T10:20:00Z")

        entry = self.fetch_timeline(check_runs=required[:1], required_checks="unit tests;lint")
        self.assertIsNone(entry["checks_completed_at"])
        entry = self.fetch_timeline(check_runs=required)
        self.assertEqual(entry["checks_completed_at"], "2026-11-27T10:20:00Z")
        entry = self.fetch_timeline(
            check_runs=[required[0], dict(name="lint", status="in_progress")],
            required_checks="unit tests;lint",
        )
        self.assertIsNone(entry["checks_completed_at"])

    def test_unset_required_checks_uses_latest_completion_across_all_runs(self):
        runs = [
            dict(name="lint", status="completed", completed_at="2026-11-27T10:20:00Z"),
            dict(name="unit tests", status="completed", completed_at="2026-11-27T10:10:00Z"),
        ]
        entry = self.fetch_timeline(check_runs=runs, required_checks=None)
        self.assertEqual(entry["checks_completed_at"], "2026-11-27T10:20:00Z")
        entry = self.fetch_timeline(
            check_runs=[*runs, dict(name="optional", status="in_progress")], required_checks=None,
        )
        self.assertIsNone(entry["checks_completed_at"])

    def test_unset_required_checks_requires_completed_at_on_all_runs(self):
        runs = [
            dict(name="lint", status="completed", completed_at="2026-11-27T10:20:00Z"),
            dict(name="unit tests", status="completed"),
        ]
        entry = self.fetch_timeline(check_runs=runs, required_checks=None)
        self.assertIsNone(entry["checks_completed_at"])

    def test_required_check_name_can_contain_a_comma(self):
        name = "test (ubuntu-latest, 3.12)"
        runs = [
            dict(name=name, status="completed", completed_at="2026-11-27T10:20:00Z"),
            dict(name="lint", status="completed", completed_at="2026-11-27T10:10:00Z"),
        ]
        for delimiter in (";", "\n"):
            with self.subTest(delimiter=delimiter):
                entry = self.fetch_timeline(
                    check_runs=runs, required_checks=f"{name}{delimiter}lint",
                )
                self.assertEqual(entry["checks_completed_at"], "2026-11-27T10:20:00Z")

    def test_independent_reviews_must_match_pr_head(self):
        def review(login, sha, minute):
            return dict(
                user={"login": login}, commit_id=sha, submitted_at=f"2026-11-27T10:{minute}:00Z",
            )

        stale = [
            review("titiz", "older", "10"), review("reviewer", "older", "11"),
            review("coderabbit", "merge", "12"), review("reviewer", None, "13"),
        ]
        orchestrator = review("yesvus-orchestrator", "older", "14")
        for reviews, expected in (
            (stale, None),
            ([*stale, review("reviewer", "current", "20")], "2026-11-27T10:20:00Z"),
            ([*stale, review("titiz", "current", "30")], "2026-11-27T10:30:00Z"),
        ):
            with self.subTest(expected=expected):
                entry = self.fetch_timeline(reviews=[*reviews, orchestrator])
                self.assertEqual(entry["independent_review_at"], expected)
                self.assertEqual(entry["orchestrator_action_at"], orchestrator["submitted_at"])


if __name__ == "__main__":
    unittest.main()
