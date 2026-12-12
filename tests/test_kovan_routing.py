"""Exercise tools/kovan/routing.py against the roster table."""
import contextlib
import http.client
import io
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from tools.kovan.jobs import Batch
from tools.kovan.routing import MODELS, TABLE, Refused, main, override, quota, quota_block, route

ROSTER = Path(__file__).resolve().parents[1] / "docs/agents/roster.md"


def roster_aliases(text, roster_names):
    """Aliases a roster routing cell names, in order.

    The roster writes an agy model as "agy <alias> (`<model>`)", and a cell
    may also mention another variant as an escalation note. The first model
    after the alias decides which alias the cell names.
    """
    found = []
    for key, name in roster_names.items():
        start = text.find(name)
        if start < 0:
            continue
        if name.startswith("agy "):
            tail = text[start + len(name):]
            mention = min((entry["model"] for entry in MODELS.values() if entry["model"] in tail),
                          key=tail.index, default=None)
            if mention not in (None, MODELS[key]["model"]):
                continue
        found.append((start, key))
    return [key for _, key in sorted(found)]


def usage(codex_short=12, codex_week=15, agy_short=20, agy_week=25):
    return {"codex": {"five_hour": codex_short, "seven_day": codex_week},
            "antigravity": {"gemini-5h": agy_short, "gemini-weekly": agy_week},
            "opencode": {"five_hour": 12, "weekly": 15, "monthly": 20}}


class RoutingTests(unittest.TestCase):
    def test_all_task_classes(self):
        expected = {
            "exact-spec": "hydrogen", "small-review-fix": "hydrogen", "page-design": "hydrogen",
            "bulk-mechanical": None, "mechanical-multi-file": "luna",
            "web-research": None, "needs-judgment": "sol",
            "hard-problem": None, "orchestrator-only": None, "pr-review": None,
        }
        self.assertEqual(expected.keys(), TABLE["tasks"].keys())
        for task, model in expected.items():
            with self.subTest(task=task):
                if model is None:
                    with self.assertRaises(Refused):
                        route(task, usage())
                else:
                    choice = route(task, usage())
                    self.assertEqual(choice["model"], MODELS[model]["model"])
                    self.assertEqual(choice["runner"], MODELS[model]["runner"])
                    self.assertEqual(choice["reason"], "roster first choice")

    def test_page_design_escalation_resolves_to_neon_high(self):
        rule = TABLE["tasks"]["page-design"]
        self.assertEqual(MODELS[rule["fallback"]]["model"], "gemini-4-neon-medium")
        self.assertEqual(
            [MODELS[name]["model"] for name in rule["escalation"]], ["gemini-4-neon-high"]
        )

    def test_headroom_thresholds_and_escalation(self):
        task = "mechanical-multi-file"
        self.assertEqual(route(task, usage(codex_short=85))["model"], MODELS["luna"]["model"])
        # The Haiku subagent is in-session, so the external fallback follows.
        self.assertEqual(route(task, usage(codex_short=85.01))["model"], MODELS["deepseek"]["model"])
        choice = route(task, usage(codex_short=86, agy_short=86))
        self.assertEqual(choice["model"], MODELS["deepseek"]["model"])
        self.assertIn("above 85%", choice["reason"])
        with self.assertRaisesRegex(Refused, "no dispatchable executor"):
            route("needs-judgment", usage(codex_short=86, agy_week=96))
        with self.assertRaisesRegex(Refused, "quota is incomplete"):
            route("needs-judgment", {"antigravity": {"gemini-5h": 1}})
        with self.assertRaisesRegex(Refused, "has no external executor"):
            route("hard-problem", usage())

    def test_codex_weekly_blocks_at_roster_gate(self):
        task = "needs-judgment"
        self.assertEqual(route(task, usage(codex_week=94.9))["model"], MODELS["sol"]["model"])
        self.assertEqual(route(task, usage(codex_week=95))["model"], MODELS["neon"]["model"])

    def test_quota_block_boundaries(self):
        cases = [
            ("codex weekly 94.9", MODELS["sol"], dict(codex_week=94.9), None),
            ("codex weekly 95", MODELS["sol"], dict(codex_week=95), "at or above 95%"),
            ("codex five-hour 85", MODELS["sol"], dict(codex_short=85), None),
            ("codex five-hour 85.1", MODELS["sol"], dict(codex_short=85.1), "above 85%"),
            ("agy weekly 94.9", MODELS["neon"], dict(agy_week=94.9), None),
            ("agy weekly 95", MODELS["neon"], dict(agy_week=95), "at or above 95%"),
            ("agy five-hour 85", MODELS["neon"], dict(agy_short=85), None),
            ("agy five-hour 85.1", MODELS["neon"], dict(agy_short=85.1), "above 85%"),
        ]
        for name, model, figures, expected in cases:
            with self.subTest(case=name):
                reason = quota_block(model, usage(**figures))
                if expected is None:
                    self.assertIsNone(reason)
                else:
                    self.assertIn(expected, reason)

    def test_opencode_quota_boundaries(self):
        cases = [
            ({"five_hour": 85, "weekly": 94.9, "monthly": 94.9}, None),
            ({"five_hour": 86, "weekly": 94, "monthly": 94}, "opencode five_hour is above 85%"),
            ({"five_hour": 85, "weekly": 95, "monthly": 94}, "opencode weekly is at or above 95%"),
            ({"five_hour": 85, "weekly": 94, "monthly": 95}, "opencode monthly is at or above 95%"),
            ({"five_hour": 85, "weekly": 94}, "opencode quota is incomplete"),
            ({}, "opencode quota is incomplete"),
        ]
        for windows, expected in cases:
            with self.subTest(windows=windows):
                metrics = {"opencode": windows} if windows else {}
                self.assertEqual(quota_block(MODELS["deepseek"], metrics), expected)

    def test_roster_routing_cells_match_the_table(self):
        roster_table = ROSTER.read_text().split("## Routing\n", 1)[1].split("\n\n- ", 1)[0]
        rows = [line.strip("|").split("|") for line in roster_table.splitlines() if line.startswith("|")][2:]
        roster_names = {
            "deepseek": "deepseek-v4.1-flash", "mimo": "mimo-v2.6-flash",
            "luna": "gpt-6-luna", "sol": "gpt-6.2-sol",
            "hydrogen": "agy hydrogen", "neon": "agy neon",
            "neon-high": "agy neon",
            "haiku": "Haiku subagent", "sonnet": "Sonnet subagent",
            "opus": "Opus subagent",
            "orchestrator": "orchestrator", "titiz": "Titiz",
        }
        self.assertEqual(roster_names.keys(), MODELS.keys())
        for key, name in roster_names.items():
            self.assertIn(name.removeprefix("agy ").lower(), MODELS[key]["model"].lower())
        self.assertEqual(len(rows), len(TABLE["tasks"]))
        for row, (task, rule) in zip(rows, TABLE["tasks"].items()):
            for text, expected in zip(
                row[1:], [rule["executors"], [rule["fallback"]] if rule["fallback"] else [],
                          rule["escalation"]]
            ):
                with self.subTest(task=task, cell=text):
                    self.assertEqual(roster_aliases(text, roster_names), expected)

    @patch("tools.kovan.routing.urlopen")
    def test_quota_query_uses_worst_series(self, request):
        rows = [{"metric": {"provider": "codex", "quota_type": "five_hour"},
                 "value": [0, str(value)]} for value in (84, 10)]
        request.return_value = io.StringIO(json.dumps({
            "status": "success", "data": {"resultType": "vector", "result": rows},
        }))
        self.assertEqual(quota("http://prom.invalid"), {"codex": {"five_hour": 84}})
        request.assert_called_once_with(
            "http://prom.invalid/api/v1/query?query=onwatch_quota_utilization_percent", timeout=5,
        )

    @patch("tools.kovan.routing.urlopen")
    def test_empty_and_invalid_quota_refuse(self, request):
        for rows in ([], [{"metric": {"provider": "codex", "quota_type": "five_hour"},
                          "value": [0, "NaN"]}]):
            request.return_value = io.StringIO(json.dumps({
                "status": "success", "data": {"resultType": "vector", "result": rows},
            }))
            with self.assertRaisesRegex(Refused, "quota is unavailable"):
                quota("http://prom.invalid")
        with self.assertRaisesRegex(Refused, "without credentials"):
            quota("http://user:pass@prom.invalid")

    @patch("tools.kovan.routing.urlopen")
    def test_quota_http_exception_refuses(self, request):
        request.side_effect = http.client.IncompleteRead(b"")
        with self.assertRaisesRegex(Refused, "quota is unavailable"):
            quota("http://prom.invalid")

    def test_quota_malformed_url_refuses(self):
        with self.assertRaisesRegex(Refused, "without credentials"):
            quota("http://[bad")


class OverrideTests(unittest.TestCase):
    def test_override_refuses_task_without_external_executor(self):
        with self.assertRaisesRegex(
            Refused, r"^hard-problem has no external executor in the routing table$"
        ):
            override("hard-problem", MODELS["luna"]["model"], "a reason", usage())

    def test_override_never_dispatches_a_hard_problem(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        now = datetime(2026, 11, 27, 12, tzinfo=UTC)
        clock = self.enterContext(patch("tools.kovan.jobs.datetime", wraps=datetime))
        clock.now.return_value = now
        launch = self.enterContext(patch("tools.kovan.jobs.launch", return_value=123))
        self.enterContext(patch("tools.kovan.jobs.quota", return_value=usage()))
        batch = Batch(directory, "http://prom.invalid", "/configured/fix",
                      now - timedelta(minutes=1))
        with self.assertRaisesRegex(Refused, "has no external executor"):
            batch.dispatch(2059, "hard-problem", "One concrete change", "job-1",
                           model=MODELS["luna"]["model"], reason="a reason")
        launch.assert_not_called()
        self.assertFalse((Path(directory) / "job-1").exists())

    def test_override_for_external_task_class_still_succeeds(self):
        choice = override("exact-spec", MODELS["luna"]["model"], " a reason ", usage())
        self.assertEqual(choice["model"], MODELS["luna"]["model"])
        self.assertEqual(choice["runner"], MODELS["luna"]["runner"])
        self.assertEqual(choice["reason"], "a reason")


class RoutingCliTests(unittest.TestCase):
    def run_cli(self, argv, env=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            rc = main(argv, env={} if env is None else env)
        return rc, stdout.getvalue(), stderr.getvalue()

    @patch("tools.kovan.routing.quota", return_value=usage())
    def test_cli_prints_runner_model_reason(self, mock_quota):
        rc, out, err = self.run_cli(["exact-spec"], env={"KOVAN_PROMETHEUS_URL": "http://prom.invalid"})
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(out, f"{MODELS['hydrogen']['runner']} {MODELS['hydrogen']['model']} roster first choice\n")
        mock_quota.assert_called_once_with("http://prom.invalid")

    @patch("tools.kovan.routing.quota", return_value=usage(codex_short=86))
    def test_cli_falls_back_when_first_executor_quota_blocked(self, _mock_quota):
        rc, out, err = self.run_cli(
            ["mechanical-multi-file"], env={"KOVAN_PROMETHEUS_URL": "http://prom.invalid"},
        )
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(
            out,
            f"{MODELS['deepseek']['runner']} {MODELS['deepseek']['model']} codex five_hour is above 85%\n",
        )

    def test_cli_refuses_when_prometheus_url_unset(self):
        for env in ({}, {"KOVAN_PROMETHEUS_URL": "   "}):
            with self.subTest(env=env):
                rc, out, err = self.run_cli(["exact-spec"], env=env)
                self.assertEqual((rc, out), (1, ""))
                self.assertIn("KOVAN_PROMETHEUS_URL", err)

    @patch("tools.kovan.routing.quota")
    def test_cli_refuses_unknown_or_non_dispatchable_class(self, mock_quota):
        for task_class in ("unknown-class", "pr-review"):
            with self.subTest(task_class=task_class):
                rc, out, err = self.run_cli(
                    [task_class], env={"KOVAN_PROMETHEUS_URL": "http://prom.invalid"},
                )
                self.assertEqual((rc, out), (1, ""))
                self.assertIn("unknown or non-dispatchable", err)
        mock_quota.assert_not_called()

    @patch("tools.kovan.routing.quota", return_value=usage(codex_short=86, agy_week=96))
    def test_cli_refuses_when_all_executors_blocked(self, _mock_quota):
        rc, out, err = self.run_cli(
            ["needs-judgment"], env={"KOVAN_PROMETHEUS_URL": "http://prom.invalid"},
        )
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("no dispatchable executor", err)

    def test_cli_refuses_bad_arguments(self):
        for argv in ([], [""], ["exact-spec", "extra"]):
            with self.subTest(argv=argv):
                rc, out, err = self.run_cli(argv, env={"KOVAN_PROMETHEUS_URL": "http://prom.invalid"})
                self.assertEqual((rc, out), (2, ""))
                self.assertIn("usage:", err)
