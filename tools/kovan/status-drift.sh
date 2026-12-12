#!/usr/bin/env bash
# Audit Project 5 against native issue status. Only --fix-native writes.
exec python3 -I - "$@" <<'PY'
import argparse
import json
import re
import subprocess
import sys

REPOS = ("yesvus/ops", "yesvus/birted", "yesvus/kovan")
BOARD = """
query($endCursor: String) {
  user(login: "yesvus") {
    projectV2(number: 5) {
      items(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isArchived
          content {
            ... on Issue { number state repository { nameWithOwner } }
          }
          fieldValueByName(name: "Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
        }
      }
    }
  }
}
"""
PULLS = """
query($owner: String!, $repo: String!, $endCursor: String) {
  repository(owner: $owner, name: $repo) {
    pullRequests(states: OPEN, first: 50, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id body
        closingIssuesReferences(first: 20) {
          totalCount
          nodes { number repository { nameWithOwner } }
        }
      }
    }
  }
}
"""
MORE_LINKS = """
query($id: ID!, $endCursor: String) {
  node(id: $id) {
    ... on PullRequest {
      closingIssuesReferences(first: 100, after: $endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes { number repository { nameWithOwner } }
      }
    }
  }
}
"""
REFERENCE = re.compile(r"(?<![\w/.-])(?:(?P<repo>[\w.-]+/[\w.-]+))?#(?P<number>[1-9][0-9]*)\b")


def gh(*args):
    return subprocess.check_output(["gh", "api", *args], text=True)


def rows(*args, jq):
    return map(json.loads, gh(*args, "--paginate", "--jq", f"{jq} | @json").splitlines())


def issue_key(issue):
    return issue["repository"]["nameWithOwner"].lower(), issue["number"]


def board_statuses():
    items = rows("graphql", "-f", f"query={BOARD}", jq=".data.user.projectV2.items.nodes[]")
    return {
        issue_key(item["content"]): (item["fieldValueByName"] or {}).get("name", "")
        for item in items
        if not item["isArchived"] and (item["content"] or {}).get("state") == "OPEN"
    }


def open_pr_references(repository):
    owner, repo = repository.split("/")
    pulls = rows("graphql", "-f", f"owner={owner}", "-f", f"repo={repo}", "-f", f"query={PULLS}",
                 jq=".data.repository.pullRequests.nodes[]")
    for pull in pulls:
        for reference in REFERENCE.finditer(pull["body"] or ""):
            yield (reference["repo"] or repository).lower(), int(reference["number"])
        links = pull["closingIssuesReferences"]
        if links["totalCount"] > len(links["nodes"]):
            issues = rows("graphql", "-f", f'id={pull["id"]}', "-f", f"query={MORE_LINKS}",
                          jq=".data.node.closingIssuesReferences.nodes[]")
        else:
            issues = links["nodes"]
        yield from map(issue_key, issues)


def main():
    parser = argparse.ArgumentParser(description="Audit Kovan Project 5 status drift", prog="status-drift.sh")
    parser.add_argument("--fix-native", action="store_true", help="copy board status to native status")
    args = parser.parse_args()
    board = board_statuses()
    references = {key for repo in REPOS for key in open_pr_references(repo)}
    fixes = []
    for repo in REPOS:
        issues = rows(f"repos/{repo}/issues?state=open&per_page=100", jq=".[] | select(.pull_request == null)")
        for issue in issues:
            number = issue["number"]
            status = board.get((repo, number), "")
            expected = "In progress" if status == "Waiting Human" else status
            native = (issue.get("status") or {}).get("name", "")
            finding = f"{repo}#{number}\t{status}\t{native}"
            if expected and expected != native:
                print(f"{finding}\tstatus mismatch")
                fixes.append((repo, number, expected))
            if "In review" in (status, native) and (repo, number) not in references:
                print(f"{finding}\tin review without an open PR")
    if args.fix_native:
        for repo, number, status in fixes:
            actual = gh("-X", "PATCH", f"repos/{repo}/issues/{number}", "-f", f"status={status}",
                        "--jq", ".status.name // empty").strip()
            if actual != status:
                sys.exit(f"Native status update was not confirmed for {repo}#{number}")


try:
    main()
except subprocess.CalledProcessError as error:
    sys.exit(f"GitHub API request failed (exit {error.returncode})")
PY
