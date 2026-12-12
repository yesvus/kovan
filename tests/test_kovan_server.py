"""Tests for the Kovan MCP HTTP/stdio entrypoint and pre-dispatch gates."""

import importlib
import json
import os
import subprocess
import sys
import tempfile
import types
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from tools.kovan import gates, routing
from tools.kovan.jobs import Batch
from tools.kovan.routing import Refused


def healthy_usage():
    return {
        "codex": {"five_hour": 10, "seven_day": 15},
        "antigravity": {"gemini-5h": 10, "gemini-weekly": 15},
        "opencode": {"five_hour": 10, "weekly": 15, "monthly": 15},
    }


def load_server_with_fake_mcp():
    calls = []
    tools = {}

    class FakeMCPServer:
        def __init__(self, name):
            self.name = name

        def tool(self, structured_output=False):
            def register(fn):
                tools[fn.__name__] = fn
                return fn
            return register

        def run(self, **kwargs):
            calls.append(kwargs)
            return kwargs

    fake_mcp = types.ModuleType("mcp")
    fake_mcp_server = types.ModuleType("mcp.server")
    fake_mcp_server.MCPServer = FakeMCPServer
    with patch.dict(sys.modules, {"mcp": fake_mcp, "mcp.server": fake_mcp_server}):
        sys.modules.pop("tools.kovan.server", None)
        module = importlib.import_module("tools.kovan.server")
    return module, tools, calls


def make_waiting_human_payload(waiting_count, *, merge=0, archived=0, other=2, human_step=None):
    def waiting_node(step, *, is_archived=False):
        return {
            "isArchived": is_archived,
            "status": {"name": "Waiting Human"},
            "humanStep": None if step is None else {"name": step},
        }

    nodes = [waiting_node(human_step) for _ in range(waiting_count)]
    nodes.extend(waiting_node("Merge") for _ in range(merge))
    nodes.extend(waiting_node(None, is_archived=True) for _ in range(archived))
    nodes.extend(
        {"isArchived": False, "status": {"name": "Todo"}, "humanStep": None}
        for _ in range(other)
    )
    return {
        "data": {
            "user": {
                "projectV2": {
                    "items": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": nodes,
                    }
                }
            }
        }
    }


class ServerTransportTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.batch_dir = Path(directory) / "day-20261205"
        self.batch_dir.mkdir()
        self.batch = Batch(self.batch_dir, "http://prom.invalid", "/configured/fix")

    def tearDown(self):
        sys.modules.pop("tools.kovan.server", None)

    def test_stdio_default_and_streamable_http_defaults(self):
        server, tools, calls = load_server_with_fake_mcp()
        env = {
            "KOVAN_BATCH_DIR": str(self.batch_dir),
            "KOVAN_PROMETHEUS_URL": "http://prom.invalid",
            "KOVAN_FIX_HELPER": "/configured/fix",
        }
        server.main(argv=[], env=env)
        self.assertEqual(calls[-1], {"transport": "stdio"})
        self.assertEqual(
            set(tools),
            {"quota", "route", "status", "list", "events", "wait_runs", "dispatch", "fix"},
        )

        server.main(argv=["--transport", "streamable-http"], env=env)
        self.assertEqual(
            calls[-1],
            {"transport": "streamable-http", "host": "127.0.0.1", "port": 8790},
        )

    def test_http_bind_is_loopback_unless_opted_in_and_manifest_sets_it(self):
        server, _, calls = load_server_with_fake_mcp()
        env = {
            "KOVAN_BATCH_DIR": str(self.batch_dir),
            "KOVAN_PROMETHEUS_URL": "http://prom.invalid",
            "KOVAN_FIX_HELPER": "/configured/fix",
            "KOVAN_MCP_TRANSPORT": "streamable-http",
        }
        server.main(argv=[], env=env)
        self.assertEqual(calls[-1]["host"], "127.0.0.1")

        env["KOVAN_MCP_HOST"] = "0.0.0.0"
        server.main(argv=[], env=env)
        self.assertEqual(calls[-1]["host"], "0.0.0.0")

        manifest = (
            Path(__file__).resolve().parent.parent
            / "plans/kovan-mcp/tezgah-deployment-patch.yaml"
        ).read_text()
        self.assertIn("--host 0.0.0.0", manifest)
        self.assertIn('name: KOVAN_MCP_HOST', manifest)
        self.assertIn('value: "0.0.0.0"', manifest)

    def test_http_host_port_from_env_and_cli_override(self):
        server, _, calls = load_server_with_fake_mcp()
        env = {
            "KOVAN_BATCH_DIR": str(self.batch_dir),
            "KOVAN_PROMETHEUS_URL": "http://prom.invalid",
            "KOVAN_FIX_HELPER": "/configured/fix",
            "KOVAN_MCP_TRANSPORT": "streamable-http",
            "KOVAN_MCP_HOST": "127.0.0.1",
            "KOVAN_MCP_PORT": "9876",
        }
        server.main(argv=[], env=env)
        self.assertEqual(
            calls[-1],
            {"transport": "streamable-http", "host": "127.0.0.1", "port": 9876},
        )

        server.main(argv=["--host", "0.0.0.0", "--port", "8791"], env=env)
        self.assertEqual(
            calls[-1],
            {"transport": "streamable-http", "host": "0.0.0.0", "port": 8791},
        )

    def test_invalid_transport_port_and_host_are_refused(self):
        server, _, _ = load_server_with_fake_mcp()
        with self.assertRaisesRegex(Refused, "unsupported transport"):
            server.run_server(self.batch, transport="sse")
        for bad_port in (0, -1, 65536, "abc", "80x", 1.5, "1.5", True, None):
            with self.subTest(bad_port=bad_port), self.assertRaisesRegex(Refused, "invalid port"):
                server.run_server(self.batch, transport="streamable-http", port=bad_port)
        for bad_host in ("", "   ", "0.0.0.0 1"):
            with self.subTest(bad_host=bad_host), self.assertRaisesRegex(Refused, "invalid host"):
                server.run_server(self.batch, transport="streamable-http", host=bad_host)


class DispatchAndFixGateTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.batch_dir = Path(directory) / "day-20261205"
        self.batch_dir.mkdir()
        self.now = datetime(2026, 12, 5, 16, tzinfo=UTC)
        for module in ("jobs", "capacity"):
            clock = self.enterContext(patch(f"tools.kovan.{module}.datetime", wraps=datetime))
            clock.now.return_value = self.now
        self.batch = Batch(self.batch_dir, "http://prom.invalid", "/configured/fix")
        self.launch = self.enterContext(patch("tools.kovan.jobs.launch", return_value=456))
        self.fetch = self.enterContext(patch("tools.kovan.jobs.quota", return_value=healthy_usage()))

    def tearDown(self):
        sys.modules.pop("tools.kovan.server", None)

    def finished_job(self, job_id="job-1"):
        job = self.batch_dir / job_id
        (job / "wt").mkdir(parents=True)
        (job / "wt/.git").write_text("gitdir: /fixture\n")
        (job / "status").write_text(f"{self.now.isoformat()} {job_id} #2183 DONE no-commits\n")
        return job

    def test_gemini_4_carbon_refused_in_routing_dispatch_and_fix(self):
        self.finished_job()
        for bad_model in ("gemini-4-carbon", "google/gemini-4-carbon-high", "GEMINI-4-CARBON"):
            with self.subTest(model=bad_model):
                with self.assertRaisesRegex(Refused, "model is not routed: gemini-4-carbon"):
                    self.batch.dispatch(2183, "exact-spec", "Scope", "job-c", model=bad_model, reason="Override")
                with self.assertRaisesRegex(Refused, "model is not routed: gemini-4-carbon"):
                    self.batch.fix("job-1", "fix-c", "Fix spec", model=bad_model, reason="Override")
        self.launch.assert_not_called()

        # Also refused if routing.json were ever to select it.
        patched_models = {
            **routing.MODELS,
            "hydrogen": {"runner": "agy", "model": "gemini-4-carbon-high"},
        }
        with patch.object(routing, "MODELS", patched_models):
            with self.assertRaisesRegex(Refused, "model is not routed: gemini-4-carbon"):
                routing.route("exact-spec", healthy_usage())

    def test_waiting_human_limit_reports_without_refusing(self):
        with patch("tools.kovan.gates._run_gh_json", return_value=make_waiting_human_payload(15)) as run_gh:
            status = gates.check_waiting_human_limit(env={})
        self.assertEqual(status, gates.WaitingHumanStatus(count=15, limit=15, notify=True))
        self.assertEqual(
            gates.format_waiting_human_log(status),
            "waiting-human count=15 limit=15 notify=true",
        )
        query = json.loads(run_gh.call_args.kwargs["input_data"])["query"]
        self.assertIn('status: fieldValueByName(name: "Status")', query)
        self.assertIn('humanStep: fieldValueByName(name: "Human step")', query)

        # Archived items do not count toward the threshold.
        with patch("tools.kovan.gates._run_gh_json", return_value=make_waiting_human_payload(14, archived=5)):
            status = gates.check_waiting_human_limit(env={})
        self.assertEqual(status, gates.WaitingHumanStatus(count=14, limit=15, notify=False))
        self.assertEqual(
            gates.format_waiting_human_log(status),
            "waiting-human count=14 limit=15 notify=false",
        )

        # Broker mode without GraphQL reports unavailable instead of refusing.
        status = gates.check_waiting_human_limit(env={"KOVAN_GITHUB_BROKER": "1"})
        self.assertEqual(status, gates.WaitingHumanStatus(count=None, limit=15, notify=False))
        self.assertEqual(gates.format_waiting_human_log(status), "waiting-human count=unavailable")

        # GraphQL error reports unavailable instead of refusing.
        with patch("tools.kovan.gates._run_gh_json", return_value={"errors": [{"message": "boom"}]}):
            status = gates.check_waiting_human_limit(env={})
        self.assertEqual(status, gates.WaitingHumanStatus(count=None, limit=15, notify=False))

        # Invalid configuration still refuses.
        for bad_limit in ("0", "-1", "abc", True):
            with self.subTest(bad_limit=bad_limit):
                with self.assertRaisesRegex(Refused, "KOVAN_MAX_WAITING_HUMAN must be a positive integer"):
                    gates.check_waiting_human_limit(env={"KOVAN_MAX_WAITING_HUMAN": bad_limit})

    def test_waiting_human_limit_skips_merge_cards(self):
        # 15 Waiting Human items where one or more have Human step Merge stay below notify threshold.
        with patch(
            "tools.kovan.gates._run_gh_json",
            return_value=make_waiting_human_payload(14, merge=1),
        ):
            self.assertEqual(
                gates.check_waiting_human_limit(env={}),
                gates.WaitingHumanStatus(count=14, limit=15, notify=False),
            )

        # Non-Merge Human step values and unset Human step values are counted; Merge is skipped.
        payload = make_waiting_human_payload(5, merge=3)
        nodes = payload["data"]["user"]["projectV2"]["items"]["nodes"]
        nodes.extend(
            {"isArchived": False, "status": {"name": "Waiting Human"}, "humanStep": {"name": "Decision"}}
            for _ in range(5)
        )
        nodes.extend(
            {"isArchived": False, "status": {"name": "Waiting Human"}, "humanStep": {"name": "Hands-on"}}
            for _ in range(4)
        )
        with patch("tools.kovan.gates._run_gh_json", return_value=payload):
            self.assertEqual(
                gates.check_waiting_human_limit(env={}),
                gates.WaitingHumanStatus(count=14, limit=15, notify=False),
            )

        # 15 non-Merge Waiting Human items (with Merge cards present) report notify=True without refusing.
        nodes.append(
            {"isArchived": False, "status": {"name": "Waiting Human"}, "humanStep": None}
        )
        with patch("tools.kovan.gates._run_gh_json", return_value=payload):
            self.assertEqual(
                gates.check_waiting_human_limit(env={}),
                gates.WaitingHumanStatus(count=15, limit=15, notify=True),
            )

    def test_padded_board_statuses_are_stripped_before_gating(self):
        for status, expected in (
            (" Triage ", "issue is in Triage"),
            (" In review ", "issue is in review"),
            (" Waiting Human ", "issue is waiting on the human"),
        ):
            row = f"OPEN|item|project|field|{status}|Todo=1|In progress=2\n"
            completed = subprocess.CompletedProcess(["bash"], 0, stdout=row, stderr="")
            with self.subTest(status=status), patch(
                "tools.kovan.gates.subprocess.run", return_value=completed
            ):
                self.assertEqual(
                    gates.read_board_status("yesvus/ops", 2183, env={}),
                    ("OPEN", status.strip()),
                )
                with self.assertRaisesRegex(Refused, expected):
                    gates.check_issue_dispatchable("day-20261205", "yesvus/ops", 2183, env={})

    def test_issue_status_refusals(self):
        for status, expected in (
            ("Triage", "issue is in Triage"),
            ("In review", "issue is in review"),
            ("Waiting Human", "issue is waiting on the human"),
        ):
            with self.subTest(status=status):
                with patch("tools.kovan.gates.read_board_status", return_value=("OPEN", status)):
                    with self.assertRaisesRegex(Refused, expected):
                        gates.check_issue_dispatchable("day-20261205", "yesvus/ops", 2183, env={})

        # Closed issue on board is refused.
        with patch("tools.kovan.gates.read_board_status", return_value=("CLOSED", "Todo")):
            with self.assertRaisesRegex(Refused, "issue #2183 is closed"):
                gates.check_issue_dispatchable("day-20261205", "yesvus/ops", 2183, env={})

        # Off-board issue falls back to native status and still refuses blocked statuses.
        with patch("tools.kovan.gates.read_board_status", return_value=(None, None)), patch(
            "tools.kovan.gates._run_gh_json",
            return_value={"state": "open", "status": {"name": "In review"}, "labels": []},
        ):
            with self.assertRaisesRegex(Refused, "issue is in review"):
                gates.check_issue_dispatchable("day-20261205", "yesvus/ops", 2183, env={})

        # OpenHands pilot label is refused.
        with patch("tools.kovan.gates.read_board_status", return_value=("OPEN", "Todo")), patch(
            "tools.kovan.gates._run_gh_json",
            return_value={"state": "open", "labels": [{"name": "executor:openhands"}]},
        ):
            with self.assertRaisesRegex(Refused, "executor:openhands"):
                gates.check_issue_dispatchable("day-20261205", "yesvus/ops", 2183, env={})

        # Broker mode without Project 5 GraphQL fails closed.
        with self.assertRaisesRegex(Refused, "issue status unavailable in broker mode"):
            gates.read_board_status("yesvus/ops", 2183, env={"KOVAN_GITHUB_BROKER": "1"})

        # Malformed board row fails closed.
        bad_row = subprocess.CompletedProcess(["bash"], 0, stdout="malformed\n", stderr="")
        with patch("tools.kovan.gates.subprocess.run", return_value=bad_row):
            with self.assertRaisesRegex(Refused, "issue status unavailable"):
                gates.read_board_status("yesvus/ops", 2183, env={})

    def test_claim_and_open_pr_checks(self):
        # Claimed by another batch is refused.
        with patch("tools.kovan.gates.read_board_status", return_value=("OPEN", "In progress")), patch(
            "tools.kovan.gates._run_gh_json",
            return_value={"state": "open", "labels": [{"name": "in-progress"}]},
        ), patch(
            "tools.kovan.gates._paginate_rest",
            return_value=[{"body": "Claimed: Tezgah batch day-20261204 job o999, branch day/2183-20261204."}],
        ):
            with self.assertRaisesRegex(Refused, "claimed by someone else"):
                gates.check_issue_dispatchable("day-20261205", "yesvus/ops", 2183, env={})

        # Claimed by the same batch and no open PR is allowed.
        def fake_paginate(endpoint, **kwargs):
            if endpoint.endswith("/comments"):
                return [{"body": "Claimed: Tezgah batch day-20261205 job o2183, branch day/2183-20261205."}]
            return []

        with patch("tools.kovan.gates.read_board_status", return_value=("OPEN", "In progress")), patch(
            "tools.kovan.gates._run_gh_json",
            return_value={"state": "open", "labels": [{"name": "in-progress"}]},
        ), patch("tools.kovan.gates._paginate_rest", side_effect=fake_paginate):
            gates.check_issue_dispatchable("day-20261205", "yesvus/ops", 2183, env={})

        # Existing open PR referencing the issue is refused.
        with patch("tools.kovan.gates.read_board_status", return_value=("OPEN", "Todo")), patch(
            "tools.kovan.gates._run_gh_json",
            return_value={"state": "open", "labels": []},
        ), patch(
            "tools.kovan.gates._paginate_rest",
            return_value=[{"number": 2700, "head": {"ref": "feat/other"}, "body": "Refs #2183"}],
        ):
            with self.assertRaisesRegex(Refused, r"already has an open PR \(#2700\)"):
                gates.check_issue_dispatchable("day-20261205", "yesvus/ops", 2183, env={})

    def test_refused_job_writes_no_waiting_human_event(self):
        # An open PR refuses dispatch, so the Waiting Human count is not logged.
        with patch(
            "tools.kovan.gates.check_waiting_human_limit",
            return_value=gates.WaitingHumanStatus(count=15, limit=15, notify=True),
        ), patch(
            "tools.kovan.gates.read_board_status", return_value=("OPEN", "Todo")
        ), patch(
            "tools.kovan.gates._run_gh_json",
            return_value={"state": "open", "labels": []},
        ), patch(
            "tools.kovan.gates._paginate_rest",
            return_value=[{"number": 2700, "head": {"ref": "feat/other"}, "body": "Refs #2183"}],
        ):
            with self.assertRaisesRegex(Refused, r"already has an open PR \(#2700\)"):
                self.batch.dispatch(2183, "exact-spec", "Scope", "job-refused")
        self.assertFalse((self.batch_dir / "events.log").exists())
        self.assertFalse((self.batch_dir / "job-refused").exists())

    def test_capacity_refused_job_writes_no_waiting_human_event(self):
        with patch(
            "tools.kovan.gates.check_waiting_human_limit",
            return_value=gates.WaitingHumanStatus(count=15, limit=15, notify=True),
        ), patch(
            "tools.kovan.gates.check_issue_dispatchable"
        ), patch.dict(
            os.environ, {"KOVAN_MAX_RUNNING": "1", "KOVAN_MAX_NEW_PER_WAKE": "10", "KOVAN_WAKE_SECONDS": "900"}
        ):
            active = self.batch_dir / "active-1"
            active.mkdir()
            (active / "status").write_text(
                f"{self.now.isoformat()} active-1 #9999 start author=codex:gpt-6-luna\n"
            )
            with self.assertRaisesRegex(Refused, "KOVAN_MAX_RUNNING=1"):
                self.batch.dispatch(2183, "exact-spec", "Scope", "job-cap-wh")
        self.assertFalse((self.batch_dir / "events.log").exists())

    def test_mcp_dispatch_logs_waiting_human_and_continues(self):
        server, tools, _ = load_server_with_fake_mcp()
        server.create_server(self.batch)

        # At the threshold, dispatch continues and logs notify=true.
        with patch("tools.kovan.gates._run_gh_json", return_value=make_waiting_human_payload(15)), patch(
            "tools.kovan.gates.check_issue_dispatchable"
        ):
            res = tools["dispatch"](2183, "exact-spec", "Scope", "job-wh-at-limit")
        self.assertTrue(res["ok"])
        events_text = (self.batch_dir / "events.log").read_text(encoding="utf-8")
        self.assertIn("job-wh-at-limit #2183 waiting-human count=15 limit=15 notify=true\n", events_text)

        # Unavailable count in broker mode also continues and logs count=unavailable.
        with patch.dict(os.environ, {"KOVAN_GITHUB_BROKER": "1"}, clear=False), patch(
            "tools.kovan.gates.check_issue_dispatchable"
        ):
            res_unavail = tools["dispatch"](2184, "exact-spec", "Scope", "job-wh-broker")
        self.assertTrue(res_unavail["ok"])
        events_text = (self.batch_dir / "events.log").read_text(encoding="utf-8")
        self.assertIn("job-wh-broker #2184 waiting-human count=unavailable\n", events_text)

    def test_mcp_dispatch_and_fix_tools_surface_all_gate_refusals(self):
        server, tools, _ = load_server_with_fake_mcp()
        server.create_server(self.batch)
        self.finished_job("job-1")

        # Invalid KOVAN_MAX_WAITING_HUMAN configuration refusal through MCP dispatch tool.
        with patch.dict(os.environ, {"KOVAN_MAX_WAITING_HUMAN": "0"}, clear=False):
            res = tools["dispatch"](2183, "exact-spec", "Scope", "job-wh")
        self.assertEqual(res, {"ok": False, "error": "KOVAN_MAX_WAITING_HUMAN must be a positive integer"})

        # Quota refusal through MCP dispatch and fix tools.
        self.fetch.return_value = {
            "codex": {"five_hour": 90, "seven_day": 99},
            "antigravity": {"gemini-5h": 90, "gemini-weekly": 99},
            "opencode": {"five_hour": 90, "weekly": 99, "monthly": 99},
        }
        res_dispatch = tools["dispatch"](2183, "exact-spec", "Scope", "job-q")
        self.assertFalse(res_dispatch["ok"])
        self.assertIn("above 85%", res_dispatch["error"])
        res_fix = tools["fix"]("job-1", "fix-q", "Fix")
        self.assertFalse(res_fix["ok"])
        self.assertIn("above 85%", res_fix["error"])

        # Capacity refusal (concurrent cap and per-tick cap) through MCP tools.
        self.fetch.return_value = healthy_usage()
        with patch("tools.kovan.jobs.gates.check_dispatch_gates"), patch.dict(
            os.environ, {"KOVAN_MAX_RUNNING": "1", "KOVAN_MAX_NEW_PER_WAKE": "10", "KOVAN_WAKE_SECONDS": "900"}
        ):
            active = self.batch_dir / "active-1"
            active.mkdir()
            (active / "status").write_text(f"{self.now.isoformat()} active-1 #9999 start author=codex:gpt-6-luna\n")
            res_cap_d = tools["dispatch"](2183, "exact-spec", "Scope", "job-cap")
            self.assertFalse(res_cap_d["ok"])
            self.assertIn("KOVAN_MAX_RUNNING=1", res_cap_d["error"])
            res_cap_f = tools["fix"]("job-1", "fix-cap", "Fix")
            self.assertFalse(res_cap_f["ok"])
            self.assertIn("KOVAN_MAX_RUNNING=1", res_cap_f["error"])
        self.launch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
