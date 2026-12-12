"""Tests for scripts/ci/pr_risk_floor.py."""

from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts/ci/pr_risk_floor.py"
sys.path.insert(0, str(SCRIPT.parent))
import pr_risk_floor as floor


class PrRiskFloorUnitTest(unittest.TestCase):
    def test_rule_files_set_high_and_owner_merge(self):
        rule_paths = (
            "AGENTS.md",
            "CLAUDE.md",
            "docs/agents/roster.md",
            ".github/pull_request_template.md",
            "docs/github-labels.md",
            "docs/rfcs/README.md",
            "runbooks/argocd-auto-registration.md",
            "docs/secrets/SEALEDSECRETS_RETIREMENT.md",
            "decisions/2026-11-30-security-findings-and-risk-tiers.md",
            ".claude/skills/kovan-orchestrate/SKILL.md",
            "docs/check-ins/2026-12-01.md",
        )
        for path in rule_paths:
            with self.subTest(path=path):
                self.assertEqual(floor.compute_floor([path]), ("risk:high", True))

    def test_critical_floor_paths(self):
        critical_paths = (
            "plans/github-app-issuer/policies/github-agent-executor.hcl",
            "plans/github-app-issuer/policies/github-agent-orchestrator.hcl",
            "infra/terraform/openbao-readers/main.tf",
            "infra/terraform/openbao-readers/github-agents.tf",
            "infra/terraform/openbao-compat/main.tf",
            "infra/terraform/openbao-readers/vars.tfvars",
            "infra/terraform/openbao-readers/vars.tfvars.json",
            "infra/terraform/openbao-compat/vars.auto.tfvars.json",
        )
        for path in critical_paths:
            with self.subTest(path=path):
                self.assertEqual(floor.compute_floor([path]), ("risk:critical", False))

    def test_high_floor_paths(self):
        high_paths = (
            "cluster/ingress/ingresses.yaml",
            "cluster/applications/ingress.yaml",
            "cluster/cloudflare-public-origin/deployment.yaml",
            "apps/birted-production/ingress.yaml",
            "cluster/secrets/openbao-manifests/tokenreview-rbac.yaml",
            "cluster/openbao/values.yaml",
            "cluster/authentik/values.yaml",
            "cluster/policies/kyverno.yaml",
            "cluster/titiz/deployment.yaml",
            "infra/terraform/openbao-readers/README.md",
            "infra/terraform/github/main.tf",
            "apps/birted-staging-cnpg/backup/scheduled-backup.yaml",
            "plans/backup-k8s/cronjob.yaml",
            "apps/leotron/deployment.yaml",
            "apps/birted-production/deployment.yaml",
            "apps/opencode-session-mcp/externalsecret.yaml",
            "cluster/kanca/secrets.yaml",
        )
        for path in high_paths:
            with self.subTest(path=path):
                self.assertEqual(floor.compute_floor([path]), ("risk:high", False))

    def test_medium_floor_paths(self):
        medium_paths = (
            ".github/workflows/gitops-validate.yml",
            "cluster/kured/daemonset.yaml",
            "apps/anki/deployment.yaml",
            "apps/dev-workspace-lab/deployment.yaml",
            "infra/terraform/cloudflare/main.tf",
            "hosts/example-host/systemd.service",
            "scripts/ci/pr_risk_floor.py",
            "tools/kovan/run-job.sh",
        )
        for path in medium_paths:
            with self.subTest(path=path):
                self.assertEqual(floor.compute_floor([path]), ("risk:medium", False))

    def test_low_floor_docs_and_tests_only(self):
        low_paths = (
            "docs/glossary.md",
            "docs/journal/2026-12-01.md",
            "runbooks/observability.md",
            "tools/kovan/README.md",
            "README.md",
            "tests/test_pr_risk_floor.py",
            "scripts/test_check_pr_risk_label.py",
            "scripts/ci/test_select_gitops_suites.py",
            "tools/kovan/fixtures/sample.json",
        )
        for path in low_paths:
            with self.subTest(path=path):
                self.assertEqual(floor.compute_floor([path]), ("risk:low", False))

    def test_mixed_lists_highest_tier_and_owner_merge_win(self):
        self.assertEqual(
            floor.compute_floor(["docs/glossary.md", "tests/test_pr_risk_floor.py"]),
            ("risk:low", False),
        )
        self.assertEqual(
            floor.compute_floor(["docs/glossary.md", ".github/workflows/ci.yml"]),
            ("risk:medium", False),
        )
        self.assertEqual(
            floor.compute_floor(["tests/test_pr_risk_floor.py", "apps/leotron/deployment.yaml"]),
            ("risk:high", False),
        )
        self.assertEqual(
            floor.compute_floor(["docs/glossary.md", "AGENTS.md"]),
            ("risk:high", True),
        )
        self.assertEqual(
            floor.compute_floor([
                "docs/glossary.md",
                "decisions/2026-11-30-pr-size-and-layout.md",
                "plans/github-app-issuer/policies/github-agent-executor.hcl",
            ]),
            ("risk:critical", True),
        )

    def test_empty_input_fails_closed_to_medium(self):
        self.assertEqual(floor.compute_floor([]), ("risk:medium", False))
        self.assertEqual(floor.compute_floor(["", "   \n"]), ("risk:medium", False))

    def test_lines_changed_raises_but_never_lowers_floor(self):
        self.assertEqual(floor.compute_floor(["docs/glossary.md"], lines_changed=399), ("risk:low", False))
        self.assertEqual(floor.compute_floor(["docs/glossary.md"], lines_changed=400), ("risk:medium", False))
        self.assertEqual(floor.compute_floor(["docs/glossary.md"], lines_changed=1000), ("risk:high", False))
        self.assertEqual(
            floor.compute_floor(["plans/github-app-issuer/policies/a.hcl"], lines_changed=5),
            ("risk:critical", False),
        )

    def test_normalizes_leading_dot_slash(self):
        self.assertEqual(floor.compute_floor(["./AGENTS.md"]), ("risk:high", True))


class PrRiskFloorCliTest(unittest.TestCase):
    def run_cli(self, paths_text: str, *extra_args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *extra_args],
            input=paths_text,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_cli_outputs_tier_only_for_non_rule_change(self):
        result = self.run_cli("docs/glossary.md\ntests/test_pr_risk_floor.py\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["risk:low"])

    def test_cli_outputs_owner_merge_on_second_line_for_rule_file(self):
        result = self.run_cli("docs/github-labels.md\nscripts/ci/pr_risk_floor.py\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["risk:high", "owner-merge"])

    def test_cli_accepts_lines_changed_and_rejects_negative(self):
        ok = self.run_cli("docs/glossary.md\n", "--lines-changed", "450")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(ok.stdout.splitlines(), ["risk:medium"])

        bad = self.run_cli("docs/glossary.md\n", "--lines-changed", "-1")
        self.assertNotEqual(bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()
