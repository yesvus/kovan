"""Exercise the broker over an actual Unix socket with fake upstreams."""
from contextlib import contextmanager, redirect_stderr
from datetime import datetime, timedelta, timezone
from io import StringIO
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import Mock, call, patch

TOOLS = Path(__file__).resolve().parents[1] / "tools/kovan"
sys.path.insert(0, str(TOOLS))
import github_broker as broker

FAKE = "fake_executor_token"
BAO = "fake_bao_client_token"
HEAD = "a" * 40
BRANCH = "day/2045-20261126"
URL = "https://github.com/yesvus/ops/pull/42"


@contextmanager
def serve(service, *, dispatcher=True):
    if dispatcher:
        service.dispatcher_uid = os.getuid()
    with tempfile.TemporaryDirectory() as root:
        path = Path(root) / "broker.sock"
        with broker.create_server(str(path), service) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            try:
                yield {"KOVAN_GITHUB_BROKER": "1", "KOVAN_BROKER_SOCKET": str(path),
                       "KOVAN_BROKER_WORKER_UID": str(os.getuid())}
            finally:
                server.shutdown()
                thread.join()


def github_response(method, url, _headers, body=None):
    path = url.removeprefix(broker.API + "/repos/yesvus/ops")
    if path == "":
        return 200, {"default_branch": "main"}, {}
    if method == "GET" and path == "/issues/2045":
        return 200, {"number": 2045, "title": "Test issue", "body": FAKE,
                     "state": "open", "labels": [{"name": "area:ci"}], "extra": BAO}, {}
    if method == "GET" and path.startswith("/issues/2045/comments?"):
        first = path.endswith("&page=1")
        return 200, [{"user": {"login": "test"}, "created_at": "now",
                      "body": "First page comment" if first else "Second page comment"}], (
                          {"Link": '<https://example.invalid/>; rel="next"'} if first else {})
    if method == "PATCH":
        return 403, None, {}
    if path.startswith("/pulls?"):
        return 200, [], {}
    if path == "/pulls" and method == "POST":
        return 201, {"html_url": URL, "number": 42}, {}
    return 201, {"ignored": FAKE}, {}


class BrokerTest(unittest.TestCase):
    def setUp(self):
        self.sender = Mock(side_effect=github_response)
        self.push = Mock()
        self.token = Mock()
        self.token.get.return_value = FAKE
        self.service = broker.Broker(self.token, self.sender, self.push)
        self.env = self.enterContext(serve(self.service))

    def client(self, action, *args, repo="yesvus/ops", view="json", capability_file=""):
        return subprocess.run([str(TOOLS / "kgh"), repo, action, view, *args],
                              env={**os.environ, **self.env, "KOVAN_JOB_CAPABILITY_FILE": str(capability_file)}, capture_output=True, text=True, timeout=5)

    def worker_capability(self):
        result = self.client("register", "job=test/job", "number=2045", f"branch={BRANCH}")
        self.assertEqual(result.returncode, 0, result.stderr)
        path = Path(self.env["KOVAN_BROKER_SOCKET"]).with_name("capability")
        path.write_text(result.stdout)
        return path

    def test_missing_unknown_and_revoked_worker_capabilities(self):
        capability = self.worker_capability()
        self.service.dispatcher_uid = None
        for path in ("", capability.with_name("unknown")):
            if path:
                path.write_text("unknown")
            result = self.client("issue-get", "number=2045", capability_file=path)
            self.assertIn("missing or invalid job capability (HTTP 403)", result.stderr)
        self.service.dispatcher_uid = os.getuid()
        result = self.client("revoke", "job=test/job")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.client("issue-get", "number=2045", capability_file=capability)
        self.assertIn("missing or invalid job capability (HTTP 403)", result.stderr)
        self.token.get.assert_not_called()

    def test_worker_refusals_do_not_contact_github(self):
        capability = self.worker_capability()
        for action, args in (
            ("push", ("branch=day/2045-20261126-other",)),
            ("push", (f"branch=+{BRANCH}",)),
            ("push", (f"branch=refs/tags/{BRANCH}",)),
            ("push", (f"branch={BRANCH}", "worktree=/tmp", f"commit={HEAD}", "force=true")),
            ("pr-edit", ("number=43", "title=t", "body=b")),
            ("pr-ready", ("number=43",)),
            ("pr-comment", ("number=43", "body=b")),
            ("issue-comment", ("number=2046", "body=b")),
            ("merge", ("number=42",)),
            ("label-add", ("number=2045", "labels=in-progress")),
            ("issue-status", ("number=2045", "status=In progress")),
            ("register", ("job=escalate", "number=2045", f"branch={BRANCH}")),
            ("revoke", ("job=test/job",)),
        ):
            with self.subTest(action=action, args=args):
                result = self.client(action, *args, capability_file=capability)
                self.assertIn("HTTP 400" if action == "merge" or "force=true" in args else "HTTP 403",
                              result.stderr)
        result = self.client("issue-comment", "number=2045", "body=b", repo="yesvus/birted",
                             capability_file=capability)
        self.assertIn("HTTP 403", result.stderr)
        self.token.get.assert_not_called()
        self.sender.assert_not_called()
        self.push.assert_not_called()

    def test_worker_can_push_comment_and_edit_only_after_its_pr_is_bound(self):
        capability = self.worker_capability()

        def respond(method, url, headers, body=None):
            if url.endswith("/pulls/42"):
                return 200, {"draft": True, "node_id": "test-node"}, {}
            if url == broker.API + "/graphql":
                return 200, {"data": {"markPullRequestReadyForReview": {
                    "pullRequest": {"isDraft": False}}}}, {}
            return github_response(method, url, headers, body)

        self.sender.side_effect = respond
        result = self.client("pr-edit", "number=42", "title=t", "body=b", capability_file=capability)
        self.assertIn("HTTP 403", result.stderr)
        result = self.client("pr-create", f"head={BRANCH}", "base=main", "title=t", "body=b")
        self.assertEqual(result.returncode, 0, result.stderr)
        for action, args in (
            ("push", (f"branch={BRANCH}", "worktree=/tmp", f"commit={HEAD}")),
            ("issue-comment", ("number=2045", "body=issue")),
            ("pr-comment", ("number=42", "body=pr")),
            ("pr-edit", ("number=42", "title=t", "body=b")),
            ("pr-ready", ("number=42",)),
        ):
            with self.subTest(action=action):
                result = self.client(action, *args, capability_file=capability)
                self.assertEqual(result.returncode, 0, result.stderr)
        self.push.assert_called_once_with("yesvus/ops", BRANCH, HEAD, "/tmp", "main", FAKE)
        self.assertEqual(self.sender.call_args.args[3]["variables"], {"id": "test-node"})

    def test_pr_ready_refuses_missing_response_keys(self):
        complete_rest = {"draft": True, "node_id": "test-node"}
        for rest, graphql in (
            ({}, {}),
            ({"draft": True}, {}),
            (complete_rest, {}),
            (complete_rest, {"data": {}}),
            (complete_rest, {"data": {"markPullRequestReadyForReview": {}}}),
            (complete_rest, {"data": {"markPullRequestReadyForReview": {"pullRequest": {}}}}),
        ):
            with self.subTest(rest=rest, graphql=graphql):
                self.sender.side_effect = [(200, rest, {}), (200, graphql, {})]
                with self.assertRaises(broker.Refused) as error:
                    self.service.handle({"action": "pr-ready", "repo": "yesvus/ops", "number": "42"},
                                        peer_uid=os.getuid())
                self.assertEqual(error.exception.status, 502)

    def test_concurrent_push_is_refused_and_slot_is_released(self):
        capability = self.worker_capability()
        started, release = Event(), Event()

        def slow_push(*_args):
            started.set()
            release.wait(10)
            raise broker.Refused(502, "test push fails")

        self.push.side_effect = slow_push
        args = (f"branch={BRANCH}", "worktree=/tmp", f"commit={HEAD}")
        thread = Thread(target=self.client, args=("push", *args), kwargs={"capability_file": capability})
        thread.start()
        try:
            self.assertTrue(started.wait(5))
            result = self.client("push", *args, capability_file=capability)
            self.assertIn("push concurrency limit reached (HTTP 429)", result.stderr)
            self.push.assert_called_once()
        finally:
            release.set()
            thread.join()
        self.push.side_effect = None
        result = self.client("push", *args, capability_file=capability)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_push_pack_byte_budget(self):
        with tempfile.TemporaryDirectory() as repo:
            env = {"PATH": broker.SAFE_PATH}
            broker.git(["init", "-q", "--template="], repo, env)
            for name in ("base", "head"):
                (Path(repo) / name).write_bytes(os.urandom(2048))
                broker.git(["add", name], repo, env)
                broker.git(["-c", "user.name=test", "-c", "user.email=test@example.invalid",
                            "commit", "-qm", name], repo, env)
                if name == "base":
                    broker.git(["update-ref", "refs/broker/base", "HEAD"], repo, env)
            head = broker.git(["rev-parse", "HEAD"], repo, env).decode().strip()
            with self.assertRaisesRegex(broker.Refused, "push exceeds byte budget") as error:
                broker.check_pack_budget(repo, env, head, time.monotonic() + 5, 1024)
            self.assertEqual(error.exception.status, 413)
            broker.check_pack_budget(repo, env, head, time.monotonic() + 5, 8192)

    def test_pack_probe_failures_are_mapped_and_process_is_reaped(self):
        for status in (502, 504):
            with self.subTest(status=status):
                pack = Mock()
                pack.poll.return_value = None
                if status == 502:
                    pack.stdin.write.side_effect = BrokenPipeError
                else:
                    pack.wait.side_effect = [subprocess.TimeoutExpired("pack-objects", 1), -9]
                with (patch.object(broker.subprocess, "Popen") as popen,
                      patch.object(broker.select, "select", return_value=([pack.stdout], [], [])),
                      patch.object(broker.os, "read", return_value=b""),
                      self.assertRaises(broker.Refused) as error):
                    popen.return_value.__enter__.return_value = pack
                    broker.check_pack_budget("/tmp", {}, HEAD, time.monotonic() + 5, 1024)
                self.assertEqual(error.exception.status, status)
                self.assertEqual(pack.method_calls[-2:], [call.kill(), call.wait()])

    def test_invalid_pack_budgets_are_rejected_at_startup(self):
        for value in ("invalid", "0", "-1"):
            with (self.subTest(value=value),
                  patch.dict(os.environ, {"KOVAN_BROKER_PUSH_MAX_BYTES": value,
                                          "KOVAN_BROKER_DISPATCHER_UID": "10000"}),
                  patch.object(broker, "create_server", side_effect=AssertionError("broker started"))):
                with self.assertRaisesRegex(SystemExit, "KOVAN_BROKER_PUSH_MAX_BYTES must be a positive integer"):
                    broker.main()

    def test_over_budget_worker_push_stops_before_publication(self):
        capability = self.worker_capability()
        self.service.push_branch = broker.push
        worktree = Path(self.env["KOVAN_BROKER_SOCKET"]).parent
        with (patch.object(broker, "git", side_effect=[b"/fake/objects\n", HEAD.encode(), b"", b""]) as git,
              patch.object(broker, "check_pack_budget", side_effect=broker.Refused(413, "push exceeds byte budget"))):
            result = self.client("push", f"branch={BRANCH}", f"worktree={worktree}", f"commit={HEAD}",
                                 capability_file=capability)
        self.assertIn("push exceeds byte budget (HTTP 413)", result.stderr)
        self.assertEqual([call.args[0][0] for call in git.call_args_list], ["rev-parse", "rev-parse", "init", "fetch"])

    def test_issue_status_view(self):
        def response(*args):
            code, data, headers = github_response(*args)
            if isinstance(data, dict) and "labels" in data:
                data["status"] = issue_status
            return code, data, headers

        self.sender.side_effect = response
        for issue_status, expected in (
            (None, "\n"),
            ({"name": "Triage"}, "Triage\n"),
            ({"name": "Todo"}, "Todo\n"),
        ):
            with self.subTest(status=issue_status):
                result = self.client("issue-get", "number=2045", view="status")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, expected)

        issue_status = {"name": []}
        result = self.client("issue-get", "number=2045", view="status")
        self.assertNotEqual(result.returncode, 0, result)
        self.assertEqual(result.stdout, "")

    def test_socket_and_filtered_response(self):
        capability_file = self.worker_capability()
        logs = StringIO()
        with redirect_stderr(logs):
            result = self.client("issue-get", "number=2045", capability_file=capability_file)
            comments = self.client("issue-comments", "number=2045", capability_file=capability_file)
        self.assertEqual(stat.S_IMODE(Path(self.env["KOVAN_BROKER_SOCKET"]).stat().st_mode), 0o660)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(comments.returncode, 0, comments.stderr)
        self.assertIn("[redacted]", result.stdout)
        self.assertIn("Second page comment", comments.stdout)
        self.assertTrue(all(call.args[1].startswith(broker.API) for call in self.sender.call_args_list))
        for secret in (FAKE, BAO):
            self.assertNotIn(secret, result.stdout + result.stderr + logs.getvalue())

    def test_issue_comments_tolerates_a_deleted_comment_author(self):
        rows = broker.filtered("issue-comments", [
            {"user": None, "created_at": "now", "body": "Comment from a deleted account"}])
        self.assertEqual(rows, [{"login": "", "created_at": "now",
                                 "body": "Comment from a deleted account"}])

    def test_denies_actions_repositories_labels_and_job_refs_before_mint(self):
        for action, repo, args in (
            ("merge", "yesvus/ops", ()), ("issue-get", "yesvus/skills", ("number=1",)),
            ("issue-get", "another/ops", ("number=1",)),
            ("label-add", "yesvus/ops", ("number=1", "labels=approved")),
            ("label-add", "yesvus/ops", ("number=1", "labels=risk:low")),
            ("pr-labels-add", "yesvus/ops", ("number=1", "labels=approved")),
            ("pr-labels-add", "yesvus/ops", ("number=1", "labels=risk:critical")),
            ("pr-labels-add", "yesvus/ops", ("number=1", "labels=risk:typo")),
            ("pr-create", "yesvus/ops", ("head=feature", "base=main", "title=t", "body=b")),
            *(("push", "yesvus/ops", (f"branch={branch}", "worktree=/tmp", f"commit={HEAD}"))
              for branch in ("main", "+" + BRANCH, BRANCH + ":refs/heads/main")),
        ):
            with self.subTest(action=action, repo=repo, args=args):
                self.assertIn("HTTP 400", self.client(action, *args, repo=repo).stderr)
        self.token.get.assert_not_called()
        self.sender.assert_not_called()
        self.push.assert_not_called()

    def test_repository_name_shape_and_allow_list(self):
        repo = "yesvus/my-repo.2"
        request = {"action": "issue-get", "repo": repo, "number": "1"}
        self.sender.side_effect = None
        self.sender.return_value = (200, {"number": 1, "title": "Test issue",
                                         "body": "", "state": "open", "labels": []}, {})
        with patch.object(broker, "allowed_repo", return_value=False) as allowed:
            with self.assertRaisesRegex(broker.Refused, "repository is not allow-listed") as refused:
                self.service.handle(request.copy(), peer_uid=os.getuid())
            self.assertEqual(refused.exception.status, 400)
            allowed.assert_called_once_with(repo)
            allowed.reset_mock()
            allowed.return_value = True
            for malformed in ("yesvus/.", "yesvus/..", "yesvus/a/b", "other/ops", "yesvus/" + "a" * 101):
                with self.subTest(repo=malformed):
                    with self.assertRaisesRegex(broker.Refused, "repository is not allow-listed") as refused:
                        self.service.handle({**request, "repo": malformed}, peer_uid=os.getuid())
                    self.assertEqual(refused.exception.status, 400)
            allowed.assert_not_called()
            self.token.get.assert_not_called()
            self.sender.assert_not_called()

            self.service.handle(request.copy(), peer_uid=os.getuid())
            allowed.assert_called_once_with(repo)
            self.token.get.assert_called_once_with()
            self.sender.assert_called_once()
            self.assertEqual(self.sender.call_args.args[:2], ("GET", f"{broker.API}/repos/{repo}/issues/1"))

    def test_pr_labels_add_allows_risk_floor_labels_on_created_pr(self):
        result = self.client("pr-create", f"head={BRANCH}", "base=main", "title=t", "body=b")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.sender.reset_mock()
        for risk_label in ("risk:low", "risk:medium", "risk:high"):
            with self.subTest(risk_label=risk_label):
                result = self.client("pr-labels-add", "number=42", "labels=area:ci", f"labels={risk_label}")
                self.assertEqual(result.returncode, 0, result.stderr)
        sent = [call.args[3]["labels"] for call in self.sender.call_args_list]
        self.assertEqual(sent, [
            ["area:ci", "risk:low"],
            ["area:ci", "risk:medium"],
            ["area:ci", "risk:high"],
        ])

    def test_pr_labels_add_refuses_risk_floor_labels_on_other_prs(self):
        result = self.client("pr-create", f"head={BRANCH}", "base=main", "title=t", "body=b")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.sender.reset_mock()
        result = self.client("pr-labels-add", "number=43", "labels=area:ci", "labels=risk:high")
        self.assertIn("HTTP 403", result.stderr)
        self.sender.assert_not_called()
        result = self.client("pr-labels-add", "number=43", "labels=area:ci")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_checks_provider_default_and_requires_status_confirmation(self):
        result = self.client("pr-create", f"head={BRANCH}", "base=master", "title=t", "body=b")
        self.assertIn("HTTP 400", result.stderr)
        self.sender.assert_called_once()
        self.sender.side_effect = None
        self.sender.return_value = (200, {"default_branch": BRANCH}, {})
        result = self.client("push", f"branch={BRANCH}", "worktree=/tmp", f"commit={HEAD}")
        self.assertIn("HTTP 400", result.stderr)
        self.push.assert_not_called()
        result = self.client("issue-status", "number=2045", "status=In progress")
        self.assertEqual(result.returncode, 44)

    def test_failed_login_does_not_attempt_mint(self):
        login = Mock(return_value=(403, {"errors": [BAO]}, {}))
        self.service.token = broker.Token(login)
        with tempfile.NamedTemporaryFile() as jwt:
            jwt.write(b"fake_service_account_jwt")
            jwt.flush()
            with patch.dict(os.environ, {"KOVAN_BROKER_SA_TOKEN_FILE": jwt.name,
                                         "KOVAN_OPENBAO_ADDR": "https://openbao.invalid"}):
                result = self.client("issue-get", "number=2045")
        self.assertIn("broker not activated (HTTP 503)", result.stderr)
        self.assertNotIn(BAO, result.stdout + result.stderr)
        login.assert_called_once()
        self.assertTrue(login.call_args.args[1].endswith("/auth/kubernetes/login"))
        self.sender.assert_not_called()

    def test_rejects_plaintext_openbao_before_login(self):
        login = Mock()
        self.service.token = broker.Token(login)
        with patch.dict(os.environ, {"KOVAN_OPENBAO_ADDR": "http://openbao.invalid"}):
            result = self.client("issue-get", "number=2045")
        self.assertIn("HTTP 503", result.stderr)
        login.assert_not_called()

    def test_token_is_reused_until_the_refresh_window(self):
        now = datetime.now(timezone.utc)
        login = Mock(side_effect=[
            (200, {"auth": {"client_token": BAO}}, {}),
            (200, {"data": {"token": FAKE, "expires_at": (now + timedelta(hours=1)).isoformat()}}, {}),
            (403, {}, {}),
        ])
        token = broker.Token(login)
        with tempfile.NamedTemporaryFile() as jwt:
            jwt.write(b"fake_service_account_jwt")
            jwt.flush()
            with patch.dict(os.environ, {"KOVAN_BROKER_SA_TOKEN_FILE": jwt.name,
                                         "KOVAN_OPENBAO_ADDR": "https://openbao.invalid"}):
                self.assertEqual(token.get(), FAKE)
                self.assertEqual(token.get(), FAKE)
                self.assertEqual(login.call_count, 2)
                token.expires = now + timedelta(minutes=9)
                with self.assertRaisesRegex(broker.Refused, "broker not activated"):
                    token.get()
        self.assertEqual(login.call_count, 3)

    def test_push_diff_ignores_default_branch_workflow_changes_after_branch_cut(self):
        worktree = Path(self.env["KOVAN_BROKER_SOCKET"]).parent
        common = "b" * 40
        calls = []

        def git(args, _cwd, _env, **_kwargs):
            calls.append(args)
            if args[:2] == ["rev-parse", "--path-format=absolute"]:
                return b"/fake/objects\n"
            if args[:2] == ["rev-parse", "--verify"]:
                return HEAD.encode()
            if args[0] == "merge-base":
                return common.encode()
            if args[0] == "diff":
                # Main's post-branch-cut workflow commit is outside common..head.
                return b""
            return b""

        with patch.object(broker, "git", side_effect=git), patch.object(broker, "check_pack_budget"):
            broker.push("yesvus/ops", BRANCH, HEAD, worktree, "main", FAKE)

        self.assertIn(["diff", "--no-renames", "--name-only", common + ".." + HEAD,
                       "--", ".github/workflows"], calls)

    def test_push_only_uses_isolated_git_and_refuses_workflow_changes(self):
        worktree = Path(self.env["KOVAN_BROKER_SOCKET"]).parent
        ref = "refs/heads/" + BRANCH
        origin = "https://github.com/yesvus/ops.git"
        for diff in (b".github/workflows/example.yml\n", b""):
            with patch.object(broker, "git", side_effect=[
                b"/fake/objects\n", HEAD.encode(), b"", b"", HEAD.encode(), diff, b"", b"", b"",
            ]) as git, patch.object(broker, "check_pack_budget"):
                if diff:
                    with self.assertRaisesRegex(broker.Refused, "workflow change needs Owner push"):
                        broker.push("yesvus/ops", BRANCH, HEAD, worktree, "main", FAKE)
                    self.assertFalse(any(call.args[0][0] == "push" for call in git.call_args_list))
                else:
                    broker.push("yesvus/ops", BRANCH, HEAD, worktree, "main", FAKE)
                    args, cwd, env = git.call_args.args
                    self.assertEqual(args, ["push", "-q", "--no-verify", "--recurse-submodules=no", origin, ref])
                    self.assertNotEqual(cwd, worktree)
                    self.assertEqual(env["GIT_CONFIG_VALUE_0"], "")
                    self.assertEqual(env["GIT_CONFIG_VALUE_2"], "false")
                    self.assertNotIn(FAKE, repr(args))

    def test_push_never_runs_a_git_binary_from_the_worktree(self):
        self.assertNotIn("", broker.SAFE_PATH.split(":"))
        worktree = Path(tempfile.mkdtemp())
        self.addCleanup(subprocess.run, ["rm", "-rf", str(worktree)], check=False)
        setup = ["/usr/bin/git", "-C", str(worktree), "-c", "user.name=test",
                 "-c", "user.email=test@example.invalid"]
        subprocess.run(["/usr/bin/git", "init", "-q", "--template=", "-b", BRANCH, str(worktree)],
                       check=True, env={**os.environ, "PATH": broker.SAFE_PATH})
        subprocess.run([*setup, "commit", "-q", "--allow-empty", "-m", "fixture"], check=True,
                       env={**os.environ, "PATH": broker.SAFE_PATH})
        head = subprocess.run([*setup, "rev-parse", "HEAD"], check=True, stdout=subprocess.PIPE,
                              env={**os.environ, "PATH": broker.SAFE_PATH}).stdout.strip().decode()
        marker = worktree / "worktree-git-ran"
        planted = worktree / "git"
        planted.write_text(f"#!/bin/sh\ntouch {marker}\nexit 0\n")
        planted.chmod(0o755)

        real_git = broker.git

        def passthrough(args, cwd, env, timeout=60):
            if args[0] in ("fetch", "merge-base", "update-ref", "push"):
                return head.encode() if args[0] == "merge-base" else b""
            return real_git(args, cwd, env, timeout=timeout)

        with patch.object(broker, "git", side_effect=passthrough), patch.object(broker, "check_pack_budget"):
            broker.push("yesvus/ops", BRANCH, head, worktree, "main", FAKE)
        self.assertFalse(marker.exists())

    def test_serves_a_second_request_while_a_push_is_blocked(self):
        started, release = Event(), Event()

        def slow_push(*_args):
            started.set()
            release.wait(10)

        self.push.side_effect = slow_push
        results = []
        thread = Thread(target=lambda: results.append(
            self.client("push", f"branch={BRANCH}", "worktree=/tmp", f"commit={HEAD}")))
        thread.start()
        try:
            self.assertTrue(started.wait(10))
            result = self.client("issue-get", "number=2045")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("Test issue", result.stdout)
            self.assertTrue(thread.is_alive())
            self.assertEqual(results, [])
        finally:
            release.set()
            thread.join()
        self.assertEqual(results[0].returncode, 0, results[0].stderr)

    def test_push_refuses_before_git_when_the_deadline_is_exhausted(self):
        self.service.push_branch = broker.push
        with patch.object(broker, "PUSH_BUDGET", 0), patch.object(broker, "git") as git:
            result = self.client("push", f"branch={BRANCH}", "worktree=/tmp", f"commit={HEAD}")
        self.assertIn("git push timed out (HTTP 504)", result.stderr)
        git.assert_not_called()


class StaleSocketTest(unittest.TestCase):
    def service(self):
        return broker.Broker(Mock(), Mock(), Mock())

    def test_missing_socket_directory_is_a_clear_error(self):
        with tempfile.TemporaryDirectory() as root:
            parent = Path(root) / "missing"
            path = str(parent / "broker.sock")
            with self.assertRaisesRegex(SystemExit, "broker socket directory unavailable"):
                broker.create_server(path, self.service())
            self.assertFalse(parent.exists())

            parent.touch()
            with self.assertRaisesRegex(SystemExit, "broker socket directory unavailable"):
                broker.create_server(path, self.service())
            self.assertTrue(parent.is_file())

    def test_replaces_a_leftover_socket_without_a_listener(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "broker.sock"
            leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            leftover.bind(str(path))
            leftover.close()
            self.assertTrue(stat.S_ISSOCK(os.lstat(path).st_mode))
            with broker.create_server(str(path), self.service()) as server:
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
                thread.start()
                try:
                    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    client.settimeout(1)
                    client.connect(str(path))
                    client.close()
                finally:
                    server.shutdown()
                    thread.join()

    def test_refuses_to_replace_a_regular_file(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "broker.sock"
            path.write_text("not a socket")
            with self.assertRaisesRegex(SystemExit, "non-socket path"):
                broker.create_server(str(path), self.service())
            self.assertEqual(path.read_text(), "not a socket")

    def test_refuses_to_replace_a_socket_that_times_out_the_probe(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "broker.sock"
            leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            leftover.bind(str(path))
            leftover.close()
            probe = Mock()
            probe.connect.side_effect = TimeoutError
            with patch.object(broker.socket, "socket", Mock(return_value=probe)):
                with self.assertRaisesRegex(SystemExit, "broker socket busy"):
                    broker.create_server(str(path), self.service())
            self.assertTrue(stat.S_ISSOCK(os.lstat(path).st_mode))

    def test_refuses_while_another_broker_listens(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "broker.sock"
            live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(live.close)
            live.bind(str(path))
            live.listen(4)
            with self.assertRaisesRegex(SystemExit, "broker already running"):
                broker.create_server(str(path), self.service())
            self.assertTrue(stat.S_ISSOCK(os.lstat(path).st_mode))
            probe, _ = live.accept()
            probe.close()
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(client.close)
            client.settimeout(1)
            client.connect(str(path))
            accepted, _ = live.accept()
            accepted.close()

    def test_refuses_a_concurrent_start_and_keeps_the_first_listener(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "broker.sock"
            first = broker.create_server(str(path), self.service())
            try:
                with self.assertRaisesRegex(SystemExit, "broker already starting"):
                    broker.create_server(str(path), self.service())
                client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.addCleanup(client.close)
                client.settimeout(1)
                client.connect(str(path))
            finally:
                first.server_close()
            self.assertTrue((Path(root) / "broker.sock.lock").exists())

    def test_recovers_the_socket_after_the_first_server_closes(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "broker.sock"
            broker.create_server(str(path), self.service()).server_close()
            second = broker.create_server(str(path), self.service())
            try:
                client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.addCleanup(client.close)
                client.settimeout(1)
                client.connect(str(path))
            finally:
                second.server_close()
