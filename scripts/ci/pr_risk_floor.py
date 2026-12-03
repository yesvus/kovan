#!/usr/bin/env python3
"""Compute the deterministic PR risk floor from changed repository paths."""

from __future__ import annotations

import argparse
from collections.abc import Iterable
from fnmatch import fnmatchcase
import sys

# Mirrors scripts/check_pr_risk_label.py RISK_LABELS ordering.
RISK_LABELS = (
    "risk:low",
    "risk:medium",
    "risk:high",
    "risk:critical",
)
RISK_RANK = {label: index for index, label in enumerate(RISK_LABELS)}

# Mirrors scripts/ci/pr_size.py soft review limits (size:L and size:XL) and test exclusions.
SIZE_MEDIUM_FLOOR_LINES = 400
SIZE_HIGH_FLOOR_LINES = 1000
TEST_DIRECTORIES = frozenset({"tests", "fixtures", "testdata"})
TEST_FILENAME_PATTERNS = ("test_*", "*_test.*", "test-*")

# Rule files and check-in plans that require Owner merge.
RULE_FILES = frozenset({
    "AGENTS.md",
    "CLAUDE.md",
    "docs/agents/roster.md",
    ".github/pull_request_template.md",
    "docs/github-labels.md",
    "docs/rfcs/README.md",
    "runbooks/argocd-auto-registration.md",
    "docs/secrets/SEALEDSECRETS_RETIREMENT.md",
})
RULE_PREFIXES = (
    "decisions/",
    ".claude/skills/",
    "docs/check-ins/",
)

# Paths whose changes directly affect live credential/policy issuance.
CRITICAL_PREFIXES = (
    "plans/github-app-issuer/policies/",
)
OPENBAO_TF_PREFIX = "infra/terraform/openbao-"
OPENBAO_TF_SUFFIXES = (".tf", ".tf.json", ".hcl", ".tfvars", ".tfvars.json")

# High-risk live security, exposure, RBAC, secrets, or backup/restore paths.
HIGH_PREFIXES = (
    "cluster/openbao/",
    "cluster/secrets/",
    "cluster/authentik/",
    "cluster/policies/",
    "cluster/titiz/",
    "cluster/ingress/",
    "cluster/cloudflare-public-origin/",
    "infra/terraform/github/",
    "plans/backup-k8s/",
    "plans/openbao-backup/",
    "plans/longhorn-recovery/",
)
HIGH_APP_DEPLOYMENTS = frozenset({
    "apps/leotron/deployment.yaml",
    "apps/birted-production/deployment.yaml",
    "apps/birted-production-catalog-worker/deployment.yaml",
    "apps/yesvus/deployment.yaml",
})
HIGH_MANIFEST_KEYWORDS = ("ingress", "rbac", "secret", "openbao", "backup", "restore")

MEDIUM_PREFIXES = (
    ".github/workflows/",
    "cluster/",
    "apps/",
    "infra/",
    "hosts/",
)

DOCS_PREFIXES = (
    "docs/",
    "runbooks/",
)


def normalize_path(raw: str) -> str:
    """Normalize a changed path from git diff output."""
    path = raw.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


def is_rule_file(path: str) -> bool:
    """Return True when path is an operating-rule or binding document."""
    return path in RULE_FILES or path.startswith(RULE_PREFIXES)


def _is_openbao_terraform(path: str) -> bool:
    return path.startswith(OPENBAO_TF_PREFIX) and path.endswith(OPENBAO_TF_SUFFIXES)


def _is_high_manifest(path: str) -> bool:
    if not path.startswith(("cluster/", "apps/")):
        return False
    lower = path.lower()
    return any(keyword in lower for keyword in HIGH_MANIFEST_KEYWORDS)


def _is_test_path(path: str) -> bool:
    parts = path.split("/")
    directories, filename = parts[:-1], parts[-1]
    if TEST_DIRECTORIES.intersection(directories):
        return True
    return any(fnmatchcase(filename, pattern) for pattern in TEST_FILENAME_PATTERNS)


def _is_doc_path(path: str) -> bool:
    if path.startswith(DOCS_PREFIXES):
        return True
    return path.lower().endswith(".md")


def classify_path(raw_path: str) -> tuple[str, bool]:
    """Return (risk_label, owner_merge) for a single changed path."""
    path = normalize_path(raw_path)
    owner_merge = is_rule_file(path)

    if path.startswith(CRITICAL_PREFIXES) or _is_openbao_terraform(path):
        return "risk:critical", owner_merge

    if (
        owner_merge
        or path.startswith(HIGH_PREFIXES)
        or path.startswith(OPENBAO_TF_PREFIX)
        or path in HIGH_APP_DEPLOYMENTS
        or _is_high_manifest(path)
    ):
        return "risk:high", owner_merge

    if path.startswith(MEDIUM_PREFIXES):
        return "risk:medium", False

    if _is_test_path(path) or _is_doc_path(path):
        return "risk:low", False

    return "risk:medium", False


def compute_floor(
    paths: Iterable[str],
    lines_changed: int | None = None,
) -> tuple[str, bool]:
    """Compute the deterministic (risk_label, owner_merge) floor for a PR."""
    cleaned = [normalize_path(item) for item in paths if item and item.strip()]
    if not cleaned:
        tier = "risk:medium"
        owner_merge = False
    else:
        tier = "risk:low"
        owner_merge = False
        for path in cleaned:
            path_tier, path_owner_merge = classify_path(path)
            if RISK_RANK[path_tier] > RISK_RANK[tier]:
                tier = path_tier
            owner_merge = owner_merge or path_owner_merge

    if lines_changed is not None:
        if lines_changed >= SIZE_HIGH_FLOOR_LINES and RISK_RANK["risk:high"] > RISK_RANK[tier]:
            tier = "risk:high"
        elif lines_changed >= SIZE_MEDIUM_FLOOR_LINES and RISK_RANK["risk:medium"] > RISK_RANK[tier]:
            tier = "risk:medium"

    return tier, owner_merge


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("--lines-changed must be non-negative")
    return parsed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--lines-changed",
        type=_non_negative_int,
        default=None,
        help="Optional counted line changes; applies size-based floor thresholds.",
    )
    parser.add_argument("-z", "--null", action="store_true", help="Read NUL-delimited paths.")
    args = parser.parse_args(argv)

    paths = sys.stdin.read().split("\0") if args.null else sys.stdin
    tier, owner_merge = compute_floor(paths, lines_changed=args.lines_changed)
    print(tier)
    if owner_merge:
        print("owner-merge")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
