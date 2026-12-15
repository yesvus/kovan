import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).with_name("fixtures") / "kovan_stats"


def run_stats(*options, batch=FIXTURES):
    return subprocess.run(
        [ROOT / "tools/kovan/stats.py", batch, "--window", "2026-11-30", *options],
        check=True, capture_output=True, text=True,
    ).stdout


class KovanStatsTests(unittest.TestCase):
    def test_shift_and_hour_boundaries(self):
        data = json.loads(run_stats("--json"))
        day, night, window = (data["shifts"][key] for key in ("day", "night", "window"))
        self.assertEqual([day["jobs_started"], night["jobs_started"], window["jobs_started"]], [2, 3, 5])
        self.assertEqual(day["job_wall_time_seconds"], {"median": 750, "p90": 1200})
        self.assertEqual(night["job_wall_time_seconds"], {"median": 900, "p90": 1200})
        self.assertEqual(day["jobs_by_runner_model"], [{
            "runner": "codex", "model": "gpt-6.2-sol", "jobs_started": 2,
            "outcomes": {"failed": 1, "pr": 1},
        }])
        self.assertEqual(len(data["hours"]), 24)
        first, shift_change, last = (data["hours"][i] for i in (0, 9, -1))
        self.assertEqual(first["start"], "2026-11-30T08:00:00+03:00")
        self.assertEqual(shift_change["start"], "2026-11-30T17:00:00+03:00")
        self.assertEqual(last["end"], "2026-12-01T08:00:00+03:00")
        self.assertEqual([first["jobs_started"], shift_change["jobs_started"], last["jobs_started"]], [1, 1, 1])

    def test_fix_durations_and_clipped_concurrency(self):
        data = json.loads(run_stats("--json"))
        day, night, window = (data["shifts"][key] for key in ("day", "night", "window"))
        self.assertEqual(day["fix_rounds_by_runner_model"], [{
            "runner": "codex", "model": "gpt-6.2-sol", "rounds_started": 1, "median_duration_seconds": 600,
        }])
        self.assertEqual(night["fix_rounds_by_runner_model"], [{
            "runner": "claude", "model": "sonnet", "rounds_started": 1, "median_duration_seconds": 420,
        }])
        self.assertEqual([day["concurrency"]["peak"], night["concurrency"]["peak"]], [2, 3])
        self.assertAlmostEqual(day["concurrency"]["average"], 1800 / (9 * 3600))
        self.assertAlmostEqual(night["concurrency"]["average"], 2820 / (15 * 3600))
        self.assertAlmostEqual(window["concurrency"]["average"], 4620 / (24 * 3600))
        self.assertAlmostEqual(data["hours"][-1]["concurrency"]["average"], 420 / 3600)

    def test_json_keys_and_unparsed_lines(self):
        data = json.loads(run_stats("--json"))
        self.assertEqual(set(data), {"window", "timezone", "shifts", "hours", "undated_unparsed_lines", "accounting"})
        self.assertEqual(set(data["shifts"]["day"]), {
            "start", "end", "jobs_started", "jobs_by_runner_model", "job_wall_time_seconds",
            "fix_rounds_started", "fix_rounds_by_runner_model", "concurrency", "unparsed_lines",
        })
        self.assertEqual([data["shifts"][key]["unparsed_lines"] for key in ("day", "night", "window")], [0, 1, 2])
        self.assertEqual(data["hours"][9]["unparsed_lines"], 1)
        self.assertEqual(data["undated_unparsed_lines"], 1)

    def test_quota_uses_merge_evidence_and_excludes_shared_windows(self):
        accounting = json.loads(run_stats(
            "--json", "--merged-prs", FIXTURES / "merged-prs.txt",
        ))["accounting"]
        group, = accounting["by_model"]
        self.assertEqual((group["tokens_in"], group["tokens_out"]), (1350, 330))
        self.assertEqual(group["estimated_runs"], 1)
        markdown = run_stats("--merged-prs", FIXTURES / "merged-prs.txt")
        self.assertIn("| tokens_in | tokens_out |", markdown)
        self.assertIn("| 1350 | 330 |", markdown)
        self.assertEqual(group["median_quota_per_merged_pr"], {"five_hour": 11, "seven_day": 2})
        pr, = accounting["by_merged_pr"]
        self.assertEqual(pr["pr"], "https://example.invalid/pull/1")
        self.assertEqual(pr["quota_delta"], {"five_hour": 11, "seven_day": 2})
        self.assertEqual(json.loads(run_stats("--json"))["accounting"]["by_merged_pr"], [])

    def test_markdown_distinguishes_zero_from_unknown_tokens(self):
        with tempfile.TemporaryDirectory() as batch:
            Path(batch, "outcomes.jsonl").write_text(json.dumps({
                "job": "a", "runner": "codex", "model": "sol", "outcome": "failed",
                "started_at": "2026-11-30T05:00:00Z", "finished_at": "2026-11-30T05:01:00Z",
                "tokens_in": 0, "tokens_out": None,
            }) + "\n")
            self.assertIn("| 0 | ? |", run_stats(batch=batch))

    def test_round_pr_takes_precedence_over_parent_pr(self):
        with tempfile.TemporaryDirectory() as batch:
            parent, own = ("https://example.invalid/pull/1", "https://example.invalid/pull/2")
            row = {
                "job": "a", "runner": "codex", "model": "sol", "outcome": "pr",
                "started_at": "2026-11-30T05:00:00Z", "finished_at": "2026-11-30T05:01:00Z",
            }
            Path(batch, "outcomes.jsonl").write_text(json.dumps(dict(row, pr=parent)) + "\n")
            Path(batch, "rounds.jsonl").write_text("".join(
                json.dumps(dict(row, round=f"fix{index}", pr=pr, quota_delta={"five_hour": index})) + "\n"
                for index, pr in enumerate((own, None), 1)
            ))
            evidence = Path(batch, "merged-prs.txt")
            evidence.write_text(f"{parent}\n{own}\n")
            data = json.loads(run_stats("--json", "--merged-prs", evidence, batch=batch))
            self.assertEqual(
                {pr["pr"]: pr["quota_delta"] for pr in data["accounting"]["by_merged_pr"]},
                {parent: {"five_hour": 2}, own: {"five_hour": 1}},
            )

    def test_unfinished_runs_have_no_duration(self):
        with tempfile.TemporaryDirectory() as batch:
            Path(batch, "events.log").write_text(
                "2026-11-30T05:00:00Z a #1 start author=codex:model reviewer=claude:sonnet\n"
                "2026-11-30T05:30:00Z a stalled job idle_seconds=1800 activity_ns=123\n",
                encoding="utf-8",
            )
            day = json.loads(run_stats("--json", batch=batch))["shifts"]["day"]
        self.assertEqual(day["jobs_started"], 1)
        self.assertEqual(day["job_wall_time_seconds"], {"median": None, "p90": None})
        self.assertEqual(day["jobs_by_runner_model"][0]["outcomes"], {})
        self.assertEqual(day["concurrency"], {"peak": 1, "average": 1800 / (9 * 3600)})

    def test_markdown_default(self):
        output = run_stats()
        for heading in ("Shifts", "Hours", "Jobs by runner and model", "Fix rounds by runner and model"):
            self.assertIn(f"## {heading}\n", output)
        self.assertIn("| day | 2 | 750 | 1200 | 1 | 2 |", output)

    def test_summary_matches_report_and_is_deterministic(self):
        expected = {
            "schema_version": 1,
            "generated_from": {"outcomes": "outcomes.jsonl", "events": "events.log"},
            **json.loads(run_stats("--json")),
        }
        with tempfile.TemporaryDirectory() as directory:
            summary_dir = Path(directory) / "nested" / "summaries"
            summary = summary_dir / "2026-11-30.json"
            self.assertEqual(run_stats("--summary-dir", summary_dir), run_stats())
            first = summary.read_bytes()
            self.assertEqual(json.loads(first), expected)
            self.assertEqual(first, (json.dumps(expected, sort_keys=True, indent=2) + "\n").encode("utf-8"))

            self.assertEqual(run_stats("--json", "--summary-dir", summary_dir), run_stats("--json"))
            self.assertEqual(summary.read_bytes(), first)
            self.assertEqual(list(summary_dir.iterdir()), [summary])

    def test_invalid_window_does_not_create_summary_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            summary_dir = Path(directory) / "summaries"
            with self.assertRaises(subprocess.CalledProcessError) as raised:
                run_stats("--window", "2026-11-31", "--summary-dir", summary_dir)
            self.assertEqual(raised.exception.returncode, 2)
            self.assertFalse(summary_dir.exists())

    def test_lead_time_phases_and_aggregation(self):
        data = json.loads(run_stats("--json", "--github-data", FIXTURES / "github-data.json"))
        lead = data["lead_time"]
        by_pr = {entry["pr"]: entry for entry in lead["by_pr"]}
        self.assertEqual(set(by_pr), {
            "https://example.invalid/pull/1",
            "https://example.invalid/pull/2",
        })
        pr1 = by_pr["https://example.invalid/pull/1"]
        self.assertEqual(pr1["shift"], "day")
        self.assertEqual(pr1["fix_round_count"], 1)
        self.assertEqual(pr1["phases"], {
            "queue": 60.0,
            "executor_run": 300.0,
            "ci_wait": 300.0,
            "independent_review_wait": 600.0,
            "orchestrator_review_wait": 600.0,
            "fix_rounds": 600.0,
            "owner_wait": 1800.0,
            "total": 35400.0,
        })
        pr2 = by_pr["https://example.invalid/pull/2"]
        self.assertEqual(pr2["shift"], "night")
        self.assertEqual(pr2["fix_round_count"], 0)
        self.assertEqual(pr2["phases"], {
            "queue": 300.0,
            "executor_run": 900.0,
            "ci_wait": 240.0,
            "independent_review_wait": 360.0,
            "orchestrator_review_wait": 240.0,
            "fix_rounds": 0.0,
            "owner_wait": 0.0,
            "total": 2100.0,
        })
        self.assertEqual(lead["summary"]["queue"], {"count": 2, "median": 180.0, "p90": 300.0, "sum": 360.0})
        self.assertEqual(lead["summary"]["executor_run"], {"count": 2, "median": 600.0, "p90": 900.0, "sum": 1200.0})
        self.assertEqual(lead["summary"]["owner_wait"], {"count": 2, "median": 900.0, "p90": 1800.0, "sum": 1800.0})
        self.assertEqual(lead["by_shift"]["day"]["fix_rounds"]["sum"], 600.0)
        self.assertEqual(lead["by_shift"]["night"]["fix_rounds"]["sum"], 0.0)
        markdown = run_stats("--github-data", FIXTURES / "github-data.json")
        self.assertIn("## Lead-time phases\n", markdown)
        self.assertIn("| owner_wait | 2 | 900 | 1800 | 1800 |", markdown)

    def test_prometheus_output_format_and_values(self):
        metric_line = re.compile(r'^kovan_[a-z0-9_]+\{[a-z_]+="[^"]*"(,[a-z_]+="[^"]*")*\} [0-9]+(?:\.[0-9]+)?$')
        with tempfile.TemporaryDirectory() as directory:
            prom_path = Path(directory) / "kovan_window.prom"
            run_stats("--github-data", FIXTURES / "github-data.json", "--prom-out", prom_path)
            text = prom_path.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertTrue(lines)
        for line in lines:
            self.assertTrue(
                line.startswith("# ") or metric_line.match(line),
                f"invalid Prometheus exposition line: {line!r}",
            )
            if not line.startswith("# "):
                for forbidden in ('pr="', 'issue="', 'job="'):
                    self.assertNotIn(forbidden, line)
        self.assertIn('kovan_window_concurrency_cap{window="2026-11-30"} 8', lines)
        self.assertIn(
            'kovan_window_lead_time_seconds_sum{window="2026-11-30",shift="window",phase="owner_wait"} 1800',
            lines,
        )
        self.assertIn(
            'kovan_window_jobs_by_outcome{window="2026-11-30",shift="day",runner="codex",model="gpt-6.2-sol",outcome="pr"} 1',
            lines,
        )

    def test_unfinished_run_concurrency_is_capped(self):
        with tempfile.TemporaryDirectory() as batch:
            Path(batch, "events.log").write_text(
                "2026-11-30T05:00:00Z orphan #1 start author=codex:model reviewer=claude:sonnet\n"
                "2026-11-30T12:00:00Z later #2 start author=codex:model reviewer=claude:sonnet\n"
                "2026-11-30T12:10:00Z later #2 end rc=0\n",
                encoding="utf-8",
            )
            data = json.loads(run_stats("--json", batch=batch))
        # Hour 0 (05:00-06:00Z) has the orphan capped at 1h; hour 4 (09:00-10:00Z) has 0 concurrency.
        self.assertEqual(data["hours"][0]["concurrency"], {"peak": 1, "average": 1.0})
        self.assertEqual(data["hours"][4]["concurrency"], {"peak": 0, "average": 0.0})
        # Hour 7 (12:00-13:00Z) sees only `later`, not `orphan`.
        self.assertEqual(data["hours"][7]["concurrency"]["peak"], 1)

    def lead_time_from(self, outcomes, github, *, rounds=()):
        with tempfile.TemporaryDirectory() as directory:
            batch = Path(directory)
            (batch / "outcomes.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in outcomes), encoding="utf-8",
            )
            (batch / "rounds.jsonl").write_text(
                "".join(json.dumps(row) + "\n" for row in rounds), encoding="utf-8",
            )
            github_data = batch / "github.json"
            github_data.write_text(json.dumps({"prs": github}), encoding="utf-8")
            data = json.loads(run_stats("--json", "--github-data", github_data, batch=batch))
        return data["lead_time"]

    def test_orchestrator_review_ends_when_owner_wait_starts(self):
        for owner_start, expected_review in (("05:20", 600.0), ("05:05", 1200.0)):
            with self.subTest(owner_start=owner_start):
                lead = self.lead_time_from(
                    [],
                    [{
                        "number": 7,
                        "created_at": "2026-11-30T05:00:00Z",
                        "independent_review_at": "2026-11-30T05:10:00Z",
                        "owner_wait_started_at": f"2026-11-30T{owner_start}:00Z",
                        "owner_wait_ended_at": "2026-11-30T05:40:00Z",
                        "orchestrator_action_at": "2026-11-30T05:30:00Z",
                        "merged_at": "2026-11-30T05:45:00Z",
                    }],
                )
                entry, = lead["by_pr"]
                self.assertEqual(entry["phases"]["orchestrator_review_wait"], expected_review)

    def test_fix_round_before_ready_keeps_positive_review_wait(self):
        pr = "https://github.com/acme/site/pull/7"
        lead = self.lead_time_from(
            [],
            [{
                "number": 7,
                "pr": pr,
                "created_at": "2026-11-30T05:00:00Z",
                "checks_completed_at": "2026-11-30T05:20:00Z",
                "independent_review_at": "2026-11-30T05:15:00Z",
                "orchestrator_action_at": "2026-11-30T05:25:00Z",
                "merged_at": "2026-11-30T05:45:00Z",
            }],
            rounds=[
                {
                    "job": "job-a", "pr": pr, "round": "f1",
                    "started_at": "2026-11-30T05:05:00Z",
                    "finished_at": "2026-11-30T05:10:00Z",
                },
                {
                    "job": "job-a", "pr": pr, "round": "f2",
                    "started_at": "2026-11-30T05:30:00Z",
                    "finished_at": "2026-11-30T05:35:00Z",
                },
            ],
        )
        entry, = lead["by_pr"]
        self.assertEqual(entry["fix_round_count"], 2)
        self.assertEqual(entry["phases"]["orchestrator_review_wait"], 300.0)

    def test_url_outcome_matches_number_only_github_record(self):
        pr = "https://github.com/acme/site/pull/7"
        lead = self.lead_time_from(
            [{
                "job": "job-a", "runner": "codex", "model": "gpt-6.2-sol", "outcome": "pr",
                "pr": pr, "started_at": "2026-11-30T05:30:00Z",
                "finished_at": "2026-11-30T05:40:00Z",
            }],
            [{
                "number": 7, "created_at": "2026-11-30T05:20:00Z",
                "checks_completed_at": "2026-11-30T05:50:00Z",
                "merged_at": "2026-11-30T06:30:00Z",
            }],
        )
        entry, = lead["by_pr"]
        self.assertEqual(entry["pr"], pr)
        self.assertEqual(entry["job"], "job-a")
        self.assertEqual(entry["phases"]["executor_run"], 600.0)
        self.assertEqual(entry["phases"]["ci_wait"], 1800.0)
        self.assertEqual(entry["phases"]["owner_wait"], 0.0)
        self.assertEqual(entry["phases"]["total"], 4200.0)

    def test_url_outcome_does_not_match_another_repository(self):
        pr = "https://github.com/acme/site/pull/7"
        other = "https://github.com/other/repo/pull/7"
        lead = self.lead_time_from(
            [{
                "job": "job-a", "runner": "codex", "model": "gpt-6.2-sol", "outcome": "pr",
                "pr": pr, "started_at": "2026-11-30T05:30:00Z",
                "finished_at": "2026-11-30T05:40:00Z",
            }],
            [{
                "number": 7, "pr": other, "created_at": "2026-11-30T05:20:00Z",
                "checks_completed_at": "2026-11-30T05:50:00Z",
            }],
        )
        by_pr = {entry["pr"]: entry for entry in lead["by_pr"]}
        self.assertEqual(set(by_pr), {pr, other})
        self.assertEqual(by_pr[pr]["phases"]["executor_run"], 600.0)
        self.assertIsNone(by_pr[pr]["phases"]["ci_wait"])
        self.assertIsNone(by_pr[pr]["phases"]["owner_wait"])
        self.assertIsNone(by_pr[other]["job"])


if __name__ == "__main__":
    unittest.main()
