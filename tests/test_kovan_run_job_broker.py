"""Exercise Kovan dispatch through the GitHub broker."""

import json
from unittest.mock import Mock

from tests.test_kovan_github_broker import FAKE, broker, github_response, serve
from tests.test_kovan_run_job import KovanRunJobMixin, STUB


class KovanRunJobBrokerTest(KovanRunJobMixin):
    def test_project_opt_in_without_project_token_never_uses_legacy_gh(self):
        sender = Mock(side_effect=github_response)
        push = Mock()
        with serve(broker.Broker(Mock(get=lambda: FAKE), sender, push)) as env:
            result, events = self.run_job(
                "project_token_missing", installed=True, requested_base="main",
                broker_env={**env, "KOVAN_PROJECT_GRAPHQL": "1",
                            "KOVAN_PROJECT_TOKEN": "", "GH_TOKEN": "unused-test-token"},
            )
        self.assertEqual(result.returncode, 0, events)
        self.assertIn("SKIP issue status unavailable", events)
        self.assertFalse(any(call[0] == "gh" for call in self.last_calls), self.last_calls)
        self.assertTrue(sender.call_args_list)
        self.assertTrue(all(call.args[0] == "GET" for call in sender.call_args_list))
        push.assert_not_called()

    def test_broker_lookup_matches_open_pr_branch(self):
        def respond(method, url, headers, body=None):
            if method == "GET" and "/pulls?state=open&" in url:
                return 200, [
                    {"number": number, "title": title, "draft": draft,
                     "head": {"ref": ref, "sha": "a" * 40, "repo": {"full_name": "yesvus/ops"}}}
                    for number, title, draft, ref in [
                        (41, "Day work", False, "day/2045-x"),
                        (42, "Night work", True, "night/2045-x"),
                        (43, "Other issue", False, "day/20450-x"),
                    ]
                ], {}
            return github_response(method, url, headers, body)

        with serve(broker.Broker(Mock(get=lambda: FAKE), respond, Mock())) as env:
            result, events = self.run_job("success", installed=True, requested_base="main", broker_env=env)

        self.assertEqual(result.returncode, 0, events)
        self.assertEqual(json.loads(self.last_open_prs), [
            {"number": 41, "title": "Day work", "headRefName": "day/2045-x", "isDraft": False},
            {"number": 42, "title": "Night work", "headRefName": "night/2045-x", "isDraft": True},
        ])

    def test_broker_dispatch_falls_back_to_label_then_pushes_and_opens_pr(self):
        sender = Mock(side_effect=github_response)
        push = Mock()
        with serve(broker.Broker(Mock(get=lambda: FAKE), sender, push)) as env:
            result, events = self.run_job("success", installed=True, requested_base="main", broker_env=env)
        self.assertEqual(result.returncode, 0, events)
        self.assertFalse(any(call[0] == "gh" or "push" in call for call in self.last_calls), self.last_calls)
        writes = [(call.args[0], call.args[1].split("/repos/yesvus/ops", 1)[1])
                  for call in sender.call_args_list if call.args[0] != "GET"]
        self.assertEqual(writes, [("PATCH", "/issues/2045"), ("POST", "/issues/2045/labels"),
                                  ("POST", "/issues/2045/comments"), ("POST", "/pulls"),
                                  ("POST", "/issues/42/labels")])
        label_call = next(
            call for call in sender.call_args_list
            if call.args[0] == "POST" and call.args[1].endswith("/issues/42/labels")
        )
        self.assertEqual(label_call.args[3], {"labels": ["area:ci", "risk:medium"]})
        push.assert_called_once()
        self.assertEqual(push.call_args.args[:2], ("yesvus/ops", "day/2045-20261126"))

    def test_job_capability_is_available_to_worker_and_revoked_on_exit(self):
        self.codex_stub = STUB.replace('elif tool == "codex":', """elif tool == "codex":
    import subprocess
    capability = Path(os.environ["KOVAN_JOB_CAPABILITY_FILE"])
    assert capability.stat().st_mode & 0o777 == 0o600
    subprocess.run([str(Path(os.environ["TEST_BATCH"]) / "kgh"), "yesvus/ops",
                    "issue-get", "json", "number=2045"], check=True, stdout=subprocess.DEVNULL)
""", 1)
        for case, returncode in (("success", 0), ("author", 17), ("no_commit", 1)):
            with self.subTest(case=case):
                service = broker.Broker(Mock(get=lambda: FAKE), github_response, Mock())
                with serve(service) as env:
                    result, events = self.run_job(case, installed=True, requested_base="main", broker_env=env)
                self.assertEqual(result.returncode, returncode, events)
                self.assertEqual(service.capabilities, {})
                self.assertEqual(service.jobs, {})

    def test_triage_status_skips_without_claim_side_effects(self):
        def respond(method, url, headers, body=None):
            status, data, extra = github_response(method, url, headers, body)
            if method == "GET" and url.endswith("/issues/2045"):
                data = {**data, "status": {"name": "Triage"}}
            return status, data, extra

        sender = Mock(side_effect=respond)
        push = Mock()
        with serve(broker.Broker(Mock(get=lambda: FAKE), sender, push)) as env:
            result, events = self.run_job(
                "triage", installed=True, requested_base="main", broker_env=env,
            )

        self.assertEqual(result.returncode, 0, events)
        self.assertIn("SKIP triage", events)
        self.assertEqual([(row["outcome"], row["stage"]) for row in self.last_outcomes],
                         [("no_change", "claim")])
        self.assertTrue(sender.call_args_list)
        self.assertTrue(all(call.args[0] == "GET" for call in sender.call_args_list), sender.call_args_list)
        self.assertFalse(any(call[0] == "codex" for call in self.last_calls), self.last_calls)
        push.assert_not_called()

    def test_broker_refuses_stacked_base_before_claim_or_worker_start(self):
        sender = Mock(side_effect=github_response)
        push = Mock()
        with serve(broker.Broker(Mock(get=lambda: FAKE), sender, push)) as env:
            result, events = self.run_job(
                "stacked_base", installed=True, requested_base="feature/parent", broker_env=env,
            )

        self.assertEqual(result.returncode, 1, events)
        self.assertIn("FAIL setup rc=1 stacked base not supported in broker mode", events)
        sender.assert_not_called()
        push.assert_not_called()
        self.assertTrue(all(call[0] == "git" for call in self.last_calls), self.last_calls)
        self.assertFalse(any("fetch" in call for call in self.last_calls), self.last_calls)
