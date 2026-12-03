"""Offline tests for the Kovan batch dispatch metrics exporter."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import stat
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import urlopen

MODULE_PATH = Path(__file__).resolve().parents[1] / "tools/kovan/metrics.py"
SPEC = importlib.util.spec_from_file_location("kovan_metrics", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
metrics = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(metrics)


def _write_outcomes(batch: Path, rows: list[dict | str]) -> None:
    lines = [row if isinstance(row, str) else json.dumps(row) for row in rows]
    (batch / "outcomes.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_status(batch: Path, job: str, lines: list[str]) -> None:
    job_dir = batch / job
    job_dir.mkdir(parents=True, exist_ok=True)
    (job_dir / "status").write_text("\n".join(lines) + "\n", encoding="utf-8")


class _BudgetStream(io.BytesIO):
    def close(self) -> None:
        self.bytes_read = self.tell()


_RECORD = '{"runner": "codex", "model": "%s", "outcome": "pr", "stage": "pr"}'


def _budget_day(root: Path, status: str = "DONE") -> tuple[Path, int, int]:
    day = root / "day-20261127"
    day.mkdir()
    _write_outcomes(day, [_RECORD % "m1"])
    _write_status(day, "worker", [status])
    return day, (day / "outcomes.jsonl").stat().st_size, (day / "worker/status").stat().st_size


class KovanMetricsRenderTests(unittest.TestCase):
    def test_empty_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = metrics.render(tmp)
        self.assertIn("# HELP kovan_job_outcomes ", output)
        self.assertIn("# TYPE kovan_job_outcomes gauge", output)
        self.assertIn("# TYPE kovan_job_duration_seconds_sum gauge", output)
        self.assertIn("# TYPE kovan_job_duration_seconds_count gauge", output)
        self.assertIn("kovan_jobs_running 0\n", output)
        self.assertIn("kovan_metrics_read_errors 0\n", output)
        self.assertNotIn("kovan_last_outcome_timestamp_seconds", output)

    def test_outcomes_durations_and_last_timestamp_across_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day1 = root / "day-20261126"
            day2 = root / "day-20261127"
            ignored = root / "night-20261127"
            day1.mkdir()
            day2.mkdir()
            ignored.mkdir()

            _write_outcomes(
                day1,
                [
                    {
                        "job": "j1",
                        "issue": "2080",
                        "runner": "codex",
                        "model": "gpt-6.2-sol",
                        "outcome": "pr",
                        "stage": "pr",
                        "started_at": "2026-11-26T10:00:00Z",
                        "finished_at": "2026-11-26T10:02:30Z",
                        "pr": "https://github.com/yesvus/ops/pull/1",
                    },
                    {
                        "job": "j2",
                        "issue": "2081",
                        "runner": "codex",
                        "model": "gpt-6.2-sol",
                        "outcome": "failed",
                        "stage": "setup",
                        "started_at": "2026-11-26T10:05:00Z",
                        "finished_at": "2026-11-26T10:05:10Z",
                        "pr": None,
                    },
                    # Negative duration: outcome counts, duration skipped, finished_at valid.
                    {
                        "job": "j3",
                        "issue": "2082",
                        "runner": "agy",
                        "model": "gemini-4",
                        "outcome": "no_change",
                        "stage": "no_commit",
                        "started_at": "2026-11-26T11:00:00Z",
                        "finished_at": "2026-11-26T10:59:00Z",
                        "pr": None,
                    },
                ],
            )
            _write_outcomes(
                day2,
                [
                    {
                        "job": "j1",
                        "issue": "2083",
                        "runner": "codex",
                        "model": "gpt-6.2-sol",
                        "outcome": "pr",
                        "stage": "pr",
                        "started_at": "2026-11-27T12:00:00+00:00",
                        "finished_at": "2026-11-27T12:01:00+00:00",
                        "pr": "https://github.com/yesvus/ops/pull/2",
                    },
                    # Unparsable / missing timestamps: outcome counts, duration skipped.
                    {
                        "job": "j4",
                        "issue": "2084",
                        "runner": "agy",
                        "model": "gemini-4",
                        "outcome": "failed",
                        "stage": "author",
                        "started_at": "not-a-timestamp",
                        "finished_at": None,
                        "pr": None,
                    },
                    # Naive timestamp without timezone: skipped for duration and last_outcome.
                    {
                        "job": "j5",
                        "issue": "2085",
                        "runner": "agy",
                        "model": "gemini-4",
                        "outcome": "failed",
                        "stage": "push",
                        "started_at": "2026-11-28T00:00:00",
                        "finished_at": "2026-11-28T00:05:00",
                        "pr": None,
                    },
                ],
            )
            # Non day-* directory must be ignored.
            _write_outcomes(
                ignored,
                [
                    {
                        "job": "x1",
                        "issue": "9999",
                        "runner": "ignored",
                        "model": "ignored",
                        "outcome": "pr",
                        "stage": "pr",
                        "started_at": "2026-11-29T00:00:00Z",
                        "finished_at": "2026-11-29T00:01:00Z",
                        "pr": None,
                    }
                ],
            )

            output = metrics.render(root)

        self.assertIn(
            'kovan_job_outcomes{runner="codex",model="gpt-6.2-sol",outcome="pr",stage="pr"} 2\n',
            output,
        )
        self.assertIn(
            'kovan_job_outcomes{runner="codex",model="gpt-6.2-sol",outcome="failed",stage="setup"} 1\n',
            output,
        )
        self.assertIn(
            'kovan_job_outcomes{runner="agy",model="gemini-4",outcome="no_change",stage="no_commit"} 1\n',
            output,
        )
        self.assertIn(
            'kovan_job_outcomes{runner="agy",model="gemini-4",outcome="failed",stage="author"} 1\n',
            output,
        )
        # codex/gpt-6.2-sol durations: 150 + 10 + 60 = 220 across 3 jobs.
        self.assertIn(
            'kovan_job_duration_seconds_sum{runner="codex",model="gpt-6.2-sol"} 220\n',
            output,
        )
        self.assertIn(
            'kovan_job_duration_seconds_count{runner="codex",model="gpt-6.2-sol"} 3\n',
            output,
        )
        self.assertNotIn('kovan_job_duration_seconds_count{runner="agy"', output)
        # Newest valid finished_at is 2026-11-27T12:01:00Z = 1795780860.
        self.assertIn("kovan_last_outcome_timestamp_seconds 1795780860\n", output)
        self.assertNotIn('runner="ignored"', output)
        self.assertIn("kovan_metrics_read_errors 0\n", output)

    def test_running_jobs_gauge_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day1 = root / "day-20261126"
            day2 = root / "day-20261127"
            day1.mkdir()
            day2.mkdir()

            _write_outcomes(
                day1,
                [
                    {
                        "job": "done_by_record",
                        "issue": "1",
                        "runner": "codex",
                        "model": "m1",
                        "outcome": "pr",
                        "stage": "pr",
                        "started_at": "2026-11-26T10:00:00Z",
                        "finished_at": "2026-11-26T10:01:00Z",
                        "pr": None,
                    }
                ],
            )
            # Active running job.
            _write_status(
                day1,
                "active1",
                [
                    "2026-11-26T10:00:00Z active1 #2080 start author=codex:m1 reviewer=none:none",
                    "2026-11-26T10:05:00Z active1 #2080 author rc=0",
                ],
            )
            # Non-terminal status, but recorded in day1 outcomes.jsonl -> not running.
            _write_status(
                day1,
                "done_by_record",
                ["2026-11-26T10:00:00Z done_by_record #1 start author=codex:m1 reviewer=none:none"],
            )
            # Terminal statuses without outcome records -> not running.
            _write_status(
                day1,
                "done_status",
                [
                    "2026-11-26T10:00:00Z done_status #2 start author=codex:m1 reviewer=none:none",
                    "2026-11-26T10:02:00Z done_status #2 DONE pr=https://example/1",
                ],
            )
            _write_status(
                day1,
                "skip_status",
                ["2026-11-26T10:00:00Z skip_status #3 SKIP claimed by someone else"],
            )
            _write_status(
                day1,
                "fail_status",
                ["2026-11-26T10:00:00Z fail_status #4 FAIL author rc=1"],
            )
            # Non-job subdirectory without a status file and empty status file -> ignored.
            (day1 / "nogh").mkdir()
            (day1 / "empty_status").mkdir()
            (day1 / "empty_status" / "status").write_text("\n  \n", encoding="utf-8")

            # Batch with no outcomes.jsonl yet, reusing job id "done_by_record" -> running.
            _write_status(
                day2,
                "done_by_record",
                ["2026-11-27T09:00:00Z done_by_record #5 start author=agy:m2 reviewer=none:none"],
            )

            output = metrics.render(root)

        self.assertIn("kovan_jobs_running 2\n", output)
        self.assertIn("kovan_metrics_read_errors 0\n", output)

    def test_robustness_invalid_lines_symlinks_non_regular_and_missing_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside_secret"
            outside.mkdir()
            (outside / "status").write_text("2026-11-27T00:00:00Z x #1 start\n", encoding="utf-8")

            # 1. Symlinked day-* directory (must not be followed).
            (root / "day-symlink").symlink_to(outside)

            day = root / "day-20261127"
            day.mkdir()
            # 2, 3, 4. Invalid JSON line, non-dict JSON, missing required fields.
            _write_outcomes(
                day,
                [
                    "{not valid json",
                    '["not", "an", "object"]',
                    {"job": "missing_fields", "runner": "codex"},
                    {
                        "job": "ok1",
                        "issue": "2080",
                        "runner": "codex",
                        "model": "m1",
                        "outcome": "pr",
                        "stage": "pr",
                        "started_at": "2026-11-27T10:00:00Z",
                        "finished_at": "2026-11-27T10:00:30Z",
                        "pr": None,
                    },
                ],
            )

            # 5. Symlinked job directory pointing to real dir with active status.
            (day / "sym_job").symlink_to(outside)
            # 6. Dangling symlinked job directory.
            (day / "dangling_job").symlink_to(root / "does_not_exist")
            # 7. Symlinked status file inside a real job dir.
            sym_status_job = day / "sym_status"
            sym_status_job.mkdir()
            (sym_status_job / "status").symlink_to(outside / "status")
            # 8. Non-regular status (directory instead of file).
            dir_status_job = day / "dir_status"
            (dir_status_job / "status").mkdir(parents=True)
            # 9. Non-regular status (FIFO) must not block.
            fifo_job = day / "fifo_status"
            fifo_job.mkdir()
            os.mkfifo(fifo_job / "status")

            # 10. Non-regular outcomes.jsonl (directory) in another batch.
            bad_day = root / "day-20261128"
            (bad_day / "outcomes.jsonl").mkdir(parents=True)

            output = metrics.render(root)

            missing_output = metrics.render(root / "no-such-root")

        self.assertIn(
            'kovan_job_outcomes{runner="codex",model="m1",outcome="pr",stage="pr"} 1\n',
            output,
        )
        self.assertIn("kovan_jobs_running 0\n", output)
        self.assertIn("kovan_metrics_read_errors 10\n", output)
        self.assertIn("kovan_metrics_read_errors 1\n", missing_output)
        self.assertIn("kovan_jobs_running 0\n", missing_output)

    def test_label_escaping_and_capping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day = root / "day-20261127"
            day.mkdir()
            prefix = "a" * 99 + '"'
            _write_outcomes(
                day,
                [
                    {
                        "job": "j1",
                        "issue": "1",
                        "runner": 'run\\ner"1\nline2',
                        "model": prefix + "suffix1",
                        "outcome": "pr",
                        "stage": "pr",
                        "started_at": "2026-11-27T10:00:00Z",
                        "finished_at": "2026-11-27T10:00:05Z",
                        "pr": None,
                    },
                    {
                        "job": "j2",
                        "issue": "2",
                        "runner": 'run\\ner"1\nline2',
                        "model": prefix + "suffix2",
                        "outcome": "pr",
                        "stage": "pr",
                        "started_at": "2026-11-27T10:00:00Z",
                        "finished_at": "2026-11-27T10:00:07Z",
                        "pr": None,
                    },
                ],
            )
            output = metrics.render(root)

        expected_runner = r'run\\ner\"1\nline2'
        expected_model = "a" * 99 + r'\"'
        expected_line = (
            f'kovan_job_outcomes{{runner="{expected_runner}",'
            f'model="{expected_model}",outcome="pr",stage="pr"}} 2\n'
        )
        self.assertIn(expected_line, output)
        # Two records with identical 100-char prefix aggregate into one series.
        self.assertEqual(output.count("kovan_job_outcomes{"), 1)
        self.assertIn(
            f'kovan_job_duration_seconds_sum{{runner="{expected_runner}",model="{expected_model}"}} 12\n',
            output,
        )

    def test_unencodable_label_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day = root / "day-20261127"
            day.mkdir()
            _write_outcomes(
                day,
                [
                    {
                        "job": "good",
                        "issue": "1",
                        "runner": "codex",
                        "model": "goodmodel",
                        "outcome": "pr",
                        "stage": "pr",
                        "started_at": "2026-11-27T10:00:00Z",
                        "finished_at": "2026-11-27T10:00:05Z",
                        "pr": None,
                    },
                    # Lone surrogate: valid JSON text, but not encodable as UTF-8.
                    '{"job": "bad", "issue": "2", "runner": "\\ud800", '
                    '"model": "badmodel", "outcome": "pr", "stage": "pr", '
                    '"started_at": "2026-11-27T10:00:00Z", '
                    '"finished_at": "2026-11-27T10:00:05Z", "pr": null}',
                ],
            )

            output = metrics.render(root)
            encoded = output.encode("utf-8")

        self.assertIn(
            'kovan_job_outcomes{runner="codex",model="goodmodel",outcome="pr",stage="pr"} 1\n',
            output,
        )
        self.assertIn("kovan_metrics_read_errors 1\n", output)
        self.assertNotIn("badmodel", encoded.decode("utf-8"))

    def test_http_server_loopback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day = root / "day-20261127"
            day.mkdir()

            server = metrics.make_server(jobs_root=root, addr="127.0.0.1", port=0)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertIn("text/plain", resp.headers.get("Content-Type", ""))
                    first_body = resp.read().decode("utf-8")
                self.assertIn("kovan_jobs_running 0\n", first_body)

                # Mutate jobs root; next scrape must re-render.
                _write_status(day, "j1", ["2026-11-27T10:00:00Z j1 #2080 start"])
                with urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    second_body = resp.read().decode("utf-8")
                self.assertIn("kovan_jobs_running 1\n", second_body)

                with self.assertRaises(HTTPError) as exc_ctx:
                    urlopen(f"http://127.0.0.1:{port}/other", timeout=5)
                self.assertEqual(exc_ctx.exception.code, 404)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_oversized_file_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day = root / "day-20261127"
            day.mkdir()
            record = {
                "job": "j1",
                "issue": "1",
                "runner": "codex",
                "model": "m1",
                "outcome": "pr",
                "stage": "pr",
                "started_at": "2026-11-27T10:00:00Z",
                "finished_at": "2026-11-27T10:00:05Z",
                "pr": None,
            }
            _write_outcomes(day, [record])
            cap = (day / "outcomes.jsonl").stat().st_size - 1

            with mock.patch.object(metrics, "MAX_FILE_BYTES", cap):
                output = metrics.render(root)

        self.assertNotIn("kovan_job_outcomes{", output)
        self.assertIn("kovan_metrics_read_errors 1\n", output)

    def test_scan_stops_after_entry_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index in range(3):
                day = root / f"day-2026112{index}"
                day.mkdir()
                _write_outcomes(
                    day,
                    [
                        {
                            "job": f"j{index}",
                            "issue": str(index),
                            "runner": "codex",
                            "model": f"m{index}",
                            "outcome": "pr",
                            "stage": "pr",
                            "started_at": "2026-11-27T10:00:00Z",
                            "finished_at": "2026-11-27T10:00:05Z",
                            "pr": None,
                        }
                    ],
                )

            # Two entries cover the first batch directory and its
            # outcomes.jsonl, so the scan stops before the second directory.
            with mock.patch.object(metrics, "MAX_ENTRIES", 2):
                output = metrics.render(root)

        self.assertIn(
            'kovan_job_outcomes{runner="codex",model="m0",outcome="pr",stage="pr"} 1\n',
            output,
        )
        self.assertNotIn('model="m1"', output)
        self.assertNotIn('model="m2"', output)
        self.assertIn("kovan_metrics_read_errors 1\n", output)

    def test_entry_cap_counts_entries_outside_day_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Sort before "day-...", so the cap is reached before the batch.
            for index in range(3):
                (root / f"before-day-{index}").mkdir()
            day = root / "day-20261127"
            day.mkdir()
            _write_outcomes(
                day,
                [
                    {
                        "job": "j1",
                        "issue": "1",
                        "runner": "codex",
                        "model": "m1",
                        "outcome": "pr",
                        "stage": "pr",
                        "started_at": "2026-11-27T10:00:00Z",
                        "finished_at": "2026-11-27T10:00:05Z",
                        "pr": None,
                    }
                ],
            )

            with mock.patch.object(metrics, "MAX_ENTRIES", 2):
                output = metrics.render(root)

        self.assertNotIn("kovan_job_outcomes{", output)
        self.assertIn("kovan_metrics_read_errors 1\n", output)

    def test_total_byte_budget_stops_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index in range(3):
                day = root / f"day-2026112{index}"
                day.mkdir()
                _write_outcomes(
                    day,
                    [
                        {
                            "job": f"j{index}",
                            "issue": str(index),
                            "runner": "codex",
                            "model": f"m{index}",
                            "outcome": "pr",
                            "stage": "pr",
                            "started_at": "2026-11-27T10:00:00Z",
                            "finished_at": "2026-11-27T10:00:05Z",
                            "pr": None,
                        }
                    ],
                )

            # Each outcomes.jsonl is about 183 bytes, so the second read
            # crosses the budget and the third batch is never read.
            with mock.patch.object(metrics, "MAX_TOTAL_BYTES", 200):
                output = metrics.render(root)

        self.assertIn(
            'kovan_job_outcomes{runner="codex",model="m0",outcome="pr",stage="pr"} 1\n',
            output,
        )
        self.assertNotIn('model="m1"', output)
        self.assertNotIn('model="m2"', output)
        self.assertIn("kovan_metrics_read_errors 1\n", output)

    def test_oversized_reads_are_charged_to_byte_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index in range(4):
                day = root / f"day-2026112{index}"
                day.mkdir()
                _write_outcomes(
                    day,
                    [
                        {
                            "job": f"j{index}",
                            "issue": str(index),
                            "runner": "codex",
                            "model": f"m{index}",
                            "outcome": "pr",
                            "stage": "pr",
                            "started_at": "2026-11-27T10:00:00Z",
                            "finished_at": "2026-11-27T10:00:05Z",
                            "pr": None,
                        }
                    ],
                )

            # Report every file as empty so the size check does not skip it.
            # Each file is then read to MAX_FILE_BYTES + 1 bytes and rejected,
            # which must still charge its bytes to the scan budget.
            real_fstat = os.fstat

            def fake_fstat(fd: int) -> mock.Mock:
                real = real_fstat(fd)
                return mock.Mock(st_mode=real.st_mode, st_size=0)

            with mock.patch.object(metrics, "MAX_FILE_BYTES", 16), mock.patch.object(
                metrics, "MAX_TOTAL_BYTES", 40
            ), mock.patch.object(metrics.os, "fstat", side_effect=fake_fstat):
                output = metrics.render(root)

        self.assertNotIn("kovan_job_outcomes{", output)
        # Two 17-byte oversized reads fit the 40-byte budget and each counts a
        # read error; the third crosses it and stops the scan. Without charging
        # oversized reads all four files would be read and reported.
        self.assertIn("kovan_metrics_read_errors 3\n", output)
        self.assertIn("kovan_jobs_running 0\n", output)

    def test_file_with_oversized_recorded_size_is_not_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big_day = root / "day-20261127"
            big_day.mkdir()
            (big_day / "outcomes.jsonl").write_bytes(b"x" * 300)
            small_day = root / "day-20261128"
            small_day.mkdir()
            _write_outcomes(
                small_day,
                [
                    {
                        "job": "j1",
                        "issue": "1",
                        "runner": "codex",
                        "model": "small",
                        "outcome": "pr",
                        "stage": "pr",
                        "started_at": "2026-11-27T10:00:00Z",
                        "finished_at": "2026-11-27T10:00:05Z",
                        "pr": None,
                    }
                ],
            )

            opened_sizes: list[int] = []
            real_fdopen = os.fdopen

            def tracking_fdopen(fd: int, *args: object, **kwargs: object) -> object:
                opened_sizes.append(os.fstat(fd).st_size)
                return real_fdopen(fd, *args, **kwargs)

            small_size = (small_day / "outcomes.jsonl").stat().st_size
            with mock.patch.object(metrics, "MAX_FILE_BYTES", 200), mock.patch.object(
                metrics.os, "fdopen", side_effect=tracking_fdopen
            ):
                output = metrics.render(root)

        # Only the 300-byte file is above the limit, so only the small one is
        # opened for reading; the oversized file still counts one read error.
        self.assertEqual(opened_sizes, [small_size])
        self.assertIn('model="small"', output)
        self.assertIn("kovan_metrics_read_errors 1\n", output)

    def test_file_over_remaining_budget_is_not_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            day, outcome, status = _budget_day(Path(tmp))
            opened, real_fdopen = [], os.fdopen

            def tracking_fdopen(fd: int, *args: object, **kwargs: object) -> object:
                opened.append(os.fstat(fd).st_size)
                return real_fdopen(fd, *args, **kwargs)

            with (
                mock.patch.object(metrics, "MAX_TOTAL_BYTES", outcome + status - 1),
                mock.patch.object(metrics.os, "fdopen", side_effect=tracking_fdopen),
            ):
                output = metrics.render(day.parent)

        self.assertEqual(opened, [outcome])
        expected = ('model="m1"', "kovan_jobs_running 0\n", "kovan_metrics_read_errors 1\n")
        for value in expected:
            self.assertIn(value, output)

    def test_file_at_exact_remaining_budget_is_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            day, outcome, status = _budget_day(Path(tmp), "RUNNING")
            with mock.patch.object(metrics, "MAX_TOTAL_BYTES", outcome + status):
                output = metrics.render(day.parent)

        expected = ('model="m1"', "kovan_jobs_running 1\n", "kovan_metrics_read_errors 0\n")
        for value in expected:
            self.assertIn(value, output)

    def test_misreported_file_sizes_stay_within_byte_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for index in range(4):
                day = root / f"day-2026112{index}"
                day.mkdir()
                _write_outcomes(day, [_RECORD % f"m{index}"])
            streams = []

            def tracking_fdopen(fd: int, *args: object, **kwargs: object) -> object:
                os.close(fd)
                streams.append(_BudgetStream(b"x" * 100))
                return streams[-1]
            def fake_fstat(fd: int) -> object:
                return mock.Mock(st_mode=stat.S_IFREG, st_size=0)

            with (
                mock.patch.object(metrics, "MAX_FILE_BYTES", 16),
                mock.patch.object(metrics, "MAX_TOTAL_BYTES", 40),
                mock.patch.object(metrics.os, "fstat", side_effect=fake_fstat),
                mock.patch.object(metrics.os, "fdopen", side_effect=tracking_fdopen),
            ):
                metrics.render(root)

        self.assertLessEqual(sum(stream.bytes_read for stream in streams), 41)  # 17+17+7

    def test_entry_cap_check_skips_outcomes_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day = root / "day-20261127"
            day.mkdir()
            _write_outcomes(
                day,
                [
                    {
                        "job": "j1",
                        "issue": "1",
                        "runner": "codex",
                        "model": "m1",
                        "outcome": "pr",
                        "stage": "pr",
                        "started_at": "2026-11-27T10:00:00Z",
                        "finished_at": "2026-11-27T10:00:05Z",
                        "pr": None,
                    }
                ],
            )
            real_read = metrics._read_regular_bytes_counted
            read_names: list[str] = []

            def tracking_read(dir_fd: int, name: str, *, budget: int | None = None):
                read_names.append(name)
                return real_read(dir_fd, name, budget=budget)

            # The batch directory consumes the only entry slot, so the cap is
            # reached before its outcomes.jsonl would be read.
            with mock.patch.object(metrics, "MAX_ENTRIES", 1), mock.patch.object(
                metrics, "_read_regular_bytes_counted", side_effect=tracking_read
            ):
                output = metrics.render(root)

        self.assertNotIn("outcomes.jsonl", read_names)
        self.assertNotIn("kovan_job_outcomes{", output)
        self.assertIn("kovan_metrics_read_errors 1\n", output)

    def test_handler_holds_render_lock(self) -> None:
        render_calls: list[bool] = []

        def fake_render(root: Path | str) -> str:
            render_calls.append(metrics._RENDER_LOCK.locked())
            return "kovan_metrics_read_errors 0\n"

        with tempfile.TemporaryDirectory() as tmp:
            server = metrics.make_server(jobs_root=tmp, addr="127.0.0.1", port=0)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with mock.patch.object(metrics, "render", fake_render):
                    with urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as resp:
                        self.assertEqual(resp.status, 200)
                        body = resp.read().decode("utf-8")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

        self.assertEqual(render_calls, [True])
        self.assertIn("kovan_metrics_read_errors 0\n", body)


if __name__ == "__main__":
    unittest.main()
