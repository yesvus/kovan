"""Exercise Kovan dispatch through the GitHub broker."""

import json
from unittest.mock import Mock

from tests.test_kovan_github_broker import FAKE, broker, github_response, serve
from tests.test_kovan_run_job import KovanRunJobMixin


class KovanRunJobBrokerTest(KovanRunJobMixin):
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
