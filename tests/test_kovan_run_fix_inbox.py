import json
import signal

if __package__:
    from .test_kovan_run_fix import KovanRunFixFixture
else:
    from test_kovan_run_fix import KovanRunFixFixture


class KovanRunFixInboxTest(KovanRunFixFixture):
    def _run_with_inbox(self, case, *args):
        stub = self.batch / "notify-inbox.sh"
        stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, signal, sys\n"
            "from pathlib import Path\n"
            "with Path(__file__).with_name('notify_calls').open('a') as calls:\n"
            "    print(json.dumps(sys.argv[1:]), file=calls)\n"
            "if os.environ['INBOX_TEST_CASE'] == 'signal_after_push' and sys.argv[3] == 'done':\n"
            "    os.kill(os.getppid(), signal.SIGTERM)\n",
            encoding="utf-8",
        )
        stub.chmod(0o755)
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        (self.job_dir / "status").write_text(
            "2026-11-27T00:00:00Z job1 #2423 DONE pr=https://github.com/yesvus/ops/pull/7\n",
            encoding="utf-8",
        )
        result = self._run(
            "job1", "fix1", "codex", "test-model", *args, installed=True,
            case="success" if case == "signal_after_push" else case,
            extra={"KOVAN_INBOX_PR": "yesvus/ops#42", "INBOX_TEST_CASE": case},
        )
        path = self.batch / "notify_calls"
        calls = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return result, [json.loads(line) for line in calls]

    def test_inbox_uses_repository_selected_before_worker(self):
        result, calls = self._run_with_inbox("rewrite_repo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.job_dir / "repo").read_text(), "yesvus/titiz\n")
        self.assertEqual(calls, [[
            "job1", "fix:fix1", "done", "yesvus/ops", "2423",
            "https://github.com/yesvus/ops/pull/7", self._origin_head(),
        ]])

    def test_inbox_notifies_once_when_signaled_after_push(self):
        result, calls = self._run_with_inbox("signal_after_push")
        self.assertEqual(result.returncode, 128 + signal.SIGTERM, result.stderr)
        self.assertIn(" pushed commits=", self._events()[-2])
        self.assertTrue(self._events()[-1].endswith("FAIL signal sig=15"))
        self.assertEqual([call[2] for call in calls], ["done"])

    def test_inbox_notifies_once_when_repository_selection_fails(self):
        result, calls = self._run_with_inbox("success", "--repo", "other/name")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertTrue(self._events()[-1].endswith("FAIL repository selection does not match job"))
        self.assertEqual([call[2] for call in calls], ["failed"])
