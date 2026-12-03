"""Exercise quota accounting against raw onWatch scrape and Kovan event fixtures."""

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / "tools" / "kovan"
with patch.object(sys, "path", [str(TOOLS), *sys.path]):
    import run_accounting

FIXTURES = Path(__file__).with_name("fixtures") / "kovan_stats"


class RunAccountingTest(unittest.TestCase):
    def test_sample_windows_require_a_bracket_and_skip_resets_or_duplicates(self):
        series = json.loads((FIXTURES / "quota-samples.json").read_text())
        self.assertEqual(run_accounting.quota_deltas(series, 100, 145),
                         {"five_hour": (10, 90, 180)})

    def test_concurrent_fix_in_another_batch_marks_shared_provider_delta(self):
        with tempfile.TemporaryDirectory() as root:
            batch = Path(root) / "day-19700101"
            peer = Path(root) / "day-19691231"
            batch.mkdir()
            peer.mkdir()
            series = json.loads((FIXTURES / "quota-samples.json").read_text())
            args = (batch, "job", None, "codex",
                    "1970-01-01T00:01:40Z", "1970-01-01T00:02:25Z")
            overlap_event = "1970-01-01T00:02:35Z peer fix start runner=codex model=luna\n"
            with (
                patch.dict(run_accounting.os.environ, {"KOVAN_PROMETHEUS_URL": "http://example.invalid"}),
                patch.object(run_accounting.time, "time", return_value=300),
                patch.object(run_accounting, "prometheus_query", return_value=series) as query,
            ):
                exclusive = run_accounting.quota_fields(*args)
                (peer / "events.log").write_text(overlap_event)
                shared = run_accounting.quota_fields(*args)
                (peer / "events.log").write_text(overlap_event.replace("runner=codex", "runner=agy"))
                other_provider = run_accounting.quota_fields(*args)
            self.assertIn('provider="codex"', query.call_args.args[1])
            self.assertEqual(shared["quota_delta"], {"five_hour": 10})
            self.assertFalse(exclusive["estimated"])
            self.assertTrue(shared["estimated"])
            self.assertFalse(other_provider["estimated"])

    def test_abandoned_start_in_earlier_batch_does_not_make_later_quota_estimated(self):
        with tempfile.TemporaryDirectory() as root:
            batch = Path(root) / "day-19700102"
            peer = Path(root) / "day-19700101"
            peer.mkdir()
            events = peer / "events.log"
            events.write_text("1970-01-01T00:00:00Z peer fix start runner=codex model=luna\n")
            args = (batch, "job", None, "codex")
            self.assertTrue(run_accounting.overlapping_runs(*args, 100, 145, 100))
            self.assertFalse(run_accounting.overlapping_runs(*args, 86400, 86445, 86400))
            for event in ("fix FAIL worker rc=1", "stalled fix=fix", "fix end rc=1"):
                with self.subTest(event=event):
                    events.write_text(
                        "1970-01-01T00:00:00Z peer fix start runner=codex model=luna\n"
                        f"1970-01-01T00:00:30Z peer {event}\n"
                    )
                    self.assertFalse(run_accounting.overlapping_runs(*args, 100, 145, 100))

    def test_unfinished_fix_uses_its_logged_timeout_and_kill_delay(self):
        with tempfile.TemporaryDirectory() as root:
            batch = Path(root)
            (batch / "events.log").write_text(
                "1970-01-01T00:00:00Z peer fix start runner=codex model=luna timeout=02h kill_after=30s\n"
            )
            args = (batch, "job", None, "codex")
            self.assertTrue(run_accounting.overlapping_runs(*args, 7229, 7240, 7229))
            self.assertFalse(run_accounting.overlapping_runs(*args, 7231, 7240, 7231))

    def test_runner_without_windows_retries_until_a_delta_is_available(self):
        series = json.loads((FIXTURES / "quota-samples.json").read_text())
        with (
            tempfile.TemporaryDirectory() as root,
            patch.dict(run_accounting.RUNNERS, {"windowless": {"provider": "codex"}}),
            patch.dict(run_accounting.os.environ, {"KOVAN_PROMETHEUS_URL": "http://example.invalid"}),
            patch.object(run_accounting.time, "time", side_effect=[170, 180]),
            patch.object(run_accounting.time, "sleep") as sleep,
            patch.object(run_accounting, "prometheus_query", side_effect=[[], series]) as query,
        ):
            result = run_accounting.quota_fields(
                root, "job", None, "windowless", "1970-01-01T00:01:40Z", "1970-01-01T00:02:25Z",
            )
        self.assertEqual(query.call_count, 2)
        sleep.assert_called_once_with(10)
        self.assertEqual(result["quota_delta"], {"five_hour": 10})
