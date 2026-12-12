import json
import os
import subprocess
import unittest
from datetime import datetime, timedelta
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "tools/kovan/notify-owner.sh"


class NotifyOwnerTest(unittest.TestCase):
    def dry_run(self, *args):
        return subprocess.run(
            [str(SCRIPT), "--dry-run", *args], capture_output=True, text=True
        )

    def test_dry_run_builds_an_alert_with_a_ten_minute_lifetime(self):
        result = self.dry_run(
            "ops-2274", "dispatch-stopped", "Verify <routing> & delivery",
            "https://github.com/yesvus/ops/issues/2274",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        alert, = json.loads(result.stdout)
        self.assertEqual(alert["labels"], {
            "alertname": "OrchestratorNotice",
            "source": "orchestrator",
            "severity": "info",
            "event": "ops-2274",
            "reason": "dispatch-stopped",
        })
        self.assertEqual(alert["annotations"], {
            "summary": "Verify <routing> & delivery",
            "url": "https://github.com/yesvus/ops/issues/2274",
        })
        start = datetime.fromisoformat(alert["startsAt"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(alert["endsAt"].replace("Z", "+00:00"))
        self.assertEqual(end - start, timedelta(minutes=10))

    def test_dry_run_caps_the_summary_and_keeps_it_raw(self):
        result = self.dry_run("leak-1", "credential-leak", "&\n" + "ş" * 300)
        self.assertEqual(result.returncode, 0, result.stderr)
        alert, = json.loads(result.stdout)
        self.assertEqual(alert["annotations"], {"summary": "& " + "ş" * 298, "url": ""})

    def test_delivery_requires_alertmanager_url(self):
        for url in (None, ""):
            with self.subTest(url=url):
                env = {**os.environ, "PATH": ""}
                env.pop("ALERTMANAGER_URL", None)
                if url is not None:
                    env["ALERTMANAGER_URL"] = url
                result = subprocess.run(
                    ["/bin/bash", str(SCRIPT), "event", "production-impact", "Summary"],
                    capture_output=True, text=True, env=env,
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stderr, "notify-owner: ALERTMANAGER_URL is required\n")
                self.assertEqual(result.stdout, "")

    def test_dry_run_rejects_invalid_arguments(self):
        for args, error in (
            (("event", "reminder", "Summary"), "Invalid notification reason"),
            (("event", "owner-action", "Summary"), "Invalid notification reason"),
            (("event", "handover", "Summary"), "Invalid notification reason"),
            (("Bad event", "production-impact", "Summary"), "Invalid event ID"),
            (("a" * 64, "production-impact", "Summary"), "Invalid event ID"),
            (("event", "production-impact", "Summary", "https://example.com"), "Expected a URL"),
            (("event", "production-impact", "Summary", "https://github.com/other/"), "Expected a URL"),
        ):
            with self.subTest(args=args):
                result = self.dry_run(*args)
                self.assertEqual(result.returncode, 2)
                self.assertIn(error, result.stderr)
                self.assertEqual(result.stdout, "")
