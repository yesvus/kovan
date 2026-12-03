"""Exercise run-fix.sh with the GitHub broker enabled, without network access."""
from unittest.mock import Mock

if __package__:
    from .test_kovan_github_broker import FAKE, broker, serve
    from .test_kovan_run_fix import KovanRunFixFixture
else:
    from test_kovan_github_broker import FAKE, broker, serve
    from test_kovan_run_fix import KovanRunFixFixture


class KovanRunFixBrokerTest(KovanRunFixFixture):
    def test_broker_reports_no_commit_against_the_synced_head(self):
        (self.job_dir / "fix1.md").write_text("Broker fix test\n", encoding="utf-8")
        head = self._origin_head()
        sender = Mock(side_effect=[
            (200, [{"number": 7, "title": "Fix", "draft": False, "head": {
                "repo": {"full_name": "yesvus/ops"}, "ref": self.branch, "sha": head}}], {}),
            (201, {}, {}),
        ])
        with serve(broker.Broker(Mock(get=lambda: FAKE), sender)) as env:
            result = self._run("job1", "fix1", "opencode", "test-model", case="no_commit", extra=env)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(self._gh_calls(), [])
        method, url, _, body = sender.call_args.args
        self.assertEqual((method, url), ("POST", broker.API + "/repos/yesvus/ops/issues/7/comments"))
        self.assertIn("ended without a commit", body["body"])
        self.assertNotIn("hooks.example.invalid", body["body"])
        self.assertEqual(self._origin_head(), head)

    def test_broker_pushes_fix_without_using_dispatcher_git_push(self):
        (self.job_dir / "fix1.md").write_text("Broker fix test\n", encoding="utf-8")
        push = Mock()
        sender = Mock(return_value=(200, {"default_branch": "main"}, {}))
        before = self._origin_head()
        with serve(broker.Broker(Mock(get=lambda: FAKE), sender, push)) as env:
            result = self._run("job1", "fix1", "codex", "test-model", extra=env)
        self.assertEqual(result.returncode, 0, self._events())
        self.assertEqual(self._gh_calls(), [])
        self.assertFalse(any("push" in call for call in self._calls()))
        push.assert_called_once()
        self.assertEqual(push.call_args.args[:2], ("yesvus/ops", self.branch))
        self.assertEqual(self._origin_head(), before)
