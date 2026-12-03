"""Refuse a generic credential.helper from the system and local scopes."""
import unittest

from test_kovan_run_fix import KovanRunFixFixture, _git

URL = "https://push.example.invalid/ops.git"


class KovanPushGuardFixTest(KovanRunFixFixture):
    def _check_refused(self, *, system_config=None):
        _git(self.main_repo, "config", "remote.origin.pushurl", URL)
        (self.job_dir / "fix1.md").write_text("Spec\n", encoding="utf-8")
        before = self._origin_head()
        extra = {"KOVAN_PUSH_URL": URL}
        if system_config:
            extra["GIT_CONFIG_SYSTEM"] = str(system_config)
        res = self._run("job1", "fix1", "codex", "test-model", extra=extra)
        self.assertNotEqual(res.returncode, 0)
        self.assertTrue(self._events()[-1].endswith("FAIL push-setup rc=1"), self._events())
        self.assertEqual(self._calls(), [])
        self.assertEqual(self._origin_head(), before)
        self.assertIn(
            "generic global credential.helper is not supported",
            (self.job_dir / "fix1.log").read_text(),
        )

    def test_refuses_generic_system_credential_helper(self):
        system_config = self.root / "gitconfig-system-scoped"
        system_config.write_text("[credential]\n\thelper = store\n", encoding="utf-8")
        self._check_refused(system_config=system_config)

    def test_refuses_generic_local_credential_helper(self):
        _git(self.main_repo, "config", "credential.helper", "store")
        self._check_refused()

    def test_refuses_generic_helper_from_onbranch_include(self):
        included = self.root / "included-helper"
        included.write_text("[credential]\n\thelper = store\n", encoding="utf-8")
        _git(self.main_repo, "config", "includeIf.onbranch:day/.path", str(included))
        self._check_refused()

    def test_refuses_generic_helper_from_worktree_config(self):
        _git(self.main_repo, "config", "extensions.worktreeConfig", "true")
        _git(self.wt, "config", "--worktree", "credential.helper", "store")
        self._check_refused()

    def test_refuses_generic_helper_from_included_system_file(self):
        included = self.root / "included-helper"
        included.write_text("[credential]\n\thelper = store\n", encoding="utf-8")
        system_config = self.root / "gitconfig-system-included"
        system_config.write_text(f"[include]\n\tpath = {included}\n", encoding="utf-8")
        self._check_refused(system_config=system_config)


if __name__ == "__main__":
    unittest.main()
