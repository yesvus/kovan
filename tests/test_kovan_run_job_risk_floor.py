"""Exercise risk-floor classification and labeling through dispatch."""

from unittest.mock import Mock

from tests.test_kovan_github_broker import FAKE, broker, github_response, serve
from tests.test_kovan_run_job import AREA_LABELS, PR, STUB, KovanRunJobMixin


POLICY = "plans/github-app-issuer/policies/café.hcl"


def worker_change(*, files=None, rename=None, remove_origin_head=False):
    """Add a real commit to the fake worker's normal dispatch flow."""
    worker_code = f"""
    import subprocess

    def git(*args):
        subprocess.run([os.environ["REAL_GIT"], *args], check=True)

    if {remove_origin_head!r}:
        git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")

    for name, content in {(files or {})!r}.items():
        target = Path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if {rename is not None!r}:
        git("config", "extensions.worktreeConfig", "true")
        git("config", "--worktree", "diff.renames", "true")
        source, destination = {rename!r}
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        git("mv", source, destination)
        assert subprocess.check_output(
            [os.environ["REAL_GIT"], "diff", "--cached", "--name-only", "-z"],
        ).split(bytes([0])) == [os.fsencode(destination), b""]
    git("add", "-A")
    git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "commit", "-qm", "feat(test): worker commit")
"""

    marker = '    if case == "leftover":'
    return STUB.replace(marker, worker_code + marker)


class KovanRunJobRiskFloorTest(KovanRunJobMixin):
    def test_warns_when_installed_risk_floor_script_is_missing(self):
        result, row, *_ = self.run_job(
            "missing_risk_floor",
            installed=True,
            pr_label_writes=AREA_LABELS,
            risk_label_write="",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertTrue(any(
            line.endswith("WARN pr_risk_floor.py not found")
            for line in self.last_events
        ), self.last_events)

    def test_applies_low_risk_floor_without_origin_head(self):
        self.codex_stub = worker_change(
            files={"docs/glossary.md": "# Glossary\n"}, remove_origin_head=True,
        )
        result, row, *_ = self.run_job(
            "success",
            installed=True,
            pr_label_writes=AREA_LABELS,
            risk_label_write="risk:low",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertNotIn("owner-merge", self.last_pr_body)
        self.assertFalse(any(
            call[:5] == ["gh", "api", "-X", "POST", "repos/yesvus/ops/issues/42/comments"]
            for call in self.last_calls
        ))

    def test_rule_file_adds_high_label_and_owner_merge_note_in_pr_body(self):
        self.codex_stub = worker_change(files={"AGENTS.md": "# Rules\n"})
        result, row, *_ = self.run_job(
            "success",
            installed=True,
            pr_label_writes=AREA_LABELS,
            risk_label_write="risk:high",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertIn("owner-merge", self.last_pr_body)
        self.assertFalse(any(
            "owner-merge" in arg for call in self.last_calls
            if call[:5] == ["gh", "api", "-X", "POST", "repos/yesvus/ops/issues/42/labels"]
            for arg in call
        ))

    def test_non_ascii_policy_posts_critical_comment_without_risk_label(self):
        self.codex_stub = worker_change(files={POLICY: "# policy\n"})
        result, row, *_ = self.run_job(
            "success",
            installed=True,
            pr_label_writes=AREA_LABELS,
            risk_label_write="",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        pr_comments = [
            call[-1].removeprefix("body=")
            for call in self.last_calls
            if call[:5] == ["gh", "api", "-X", "POST", "repos/yesvus/ops/issues/42/comments"]
        ]
        self.assertEqual(len(pr_comments), 1)
        self.assertIn("Risk floor: risk:critical", pr_comments[0])
        self.assertIn("orchestrator must review and apply risk:critical", pr_comments[0])

    def test_renaming_rule_file_preserves_owner_merge_floor(self):
        self.codex_stub = worker_change(rename=("AGENTS.md", "docs/rules.md"))
        def prepare_base(repo, git):
            (repo / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
            git("add", "AGENTS.md")

        self.prepare_base = prepare_base
        result, row, *_ = self.run_job(
            "success",
            installed=True,
            pr_label_writes=AREA_LABELS,
            risk_label_write="risk:high",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(row, {"outcome": "pr", "stage": "pr", "pr": PR})
        self.assertIn("Risk floor: risk:high (owner-merge", self.last_pr_body)

    def test_broker_critical_floor_copies_area_label_and_posts_pr_comment(self):
        self.codex_stub = worker_change(files={"infra/terraform/openbao-readers/main.tf": "# Terraform\n"})
        sender = Mock(side_effect=github_response)
        push = Mock()
        with serve(broker.Broker(Mock(get=lambda: FAKE), sender, push)) as env:
            result, events = self.run_job(
                "success",
                installed=True,
                requested_base="main",
                broker_env=env,
            )
        self.assertEqual(result.returncode, 0, events)
        label_call = next(
            call for call in sender.call_args_list
            if call.args[0] == "POST" and call.args[1].endswith("/issues/42/labels")
        )
        self.assertEqual(label_call.args[3], {"labels": ["area:ci"]})
        comment_calls = [
            call.args[3]["body"]
            for call in sender.call_args_list
            if call.args[0] == "POST" and call.args[1].endswith("/issues/42/comments")
        ]
        self.assertEqual(len(comment_calls), 1)
        self.assertIn("Risk floor: risk:critical", comment_calls[0])
