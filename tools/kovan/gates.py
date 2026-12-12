"""Pre-dispatch admission gates matching dispatch-job.sh and run-job.sh."""

import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from .routing import Refused

DEFAULT_REPO = "yesvus/ops"
DEFAULT_MAX_WAITING_HUMAN = 15
WAITING_HUMAN_STATUS = "Waiting Human"
EXCLUDED_HUMAN_STEP = "Merge"
GH_TIMEOUT_SECONDS = 30

BOARD_ROW_PATTERN = re.compile(
    r"^(OPEN|CLOSED)\|[^|\s]+\|[^|\s]+\|[^|\s]+\|[^|]*"
    r"\|([^|=]+=[^|\s]+)(\|[^|=]+=[^|\s]+)*$"
)

WAITING_HUMAN_QUERY = """
query($cursor: String) {
  user(login: "yesvus") {
    projectV2(number: 5) {
      items(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          isArchived
          status: fieldValueByName(name: "Status") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
          humanStep: fieldValueByName(name: "Human step") {
            ... on ProjectV2ItemFieldSingleSelectValue { name }
          }
        }
      }
    }
  }
}
"""


def _waiting_human_limit(environ):
    raw = environ.get("KOVAN_MAX_WAITING_HUMAN", str(DEFAULT_MAX_WAITING_HUMAN))
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise Refused("KOVAN_MAX_WAITING_HUMAN must be a positive integer") from None
    if isinstance(raw, bool) or value < 1:
        raise Refused("KOVAN_MAX_WAITING_HUMAN must be a positive integer")
    return value


def _project_env(environ):
    env = dict(environ)
    token = env.get("KOVAN_PROJECT_TOKEN", "")
    if token:
        env["GH_TOKEN"] = token
    return env


def _run_gh_json(args, *, env, input_data=None, error_message):
    try:
        result = subprocess.run(
            ["gh", "api", *args],
            input=input_data,
            capture_output=True,
            text=True,
            check=True,
            timeout=GH_TIMEOUT_SECONDS,
            env=env,
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise Refused(error_message) from None


def _paginate_rest(endpoint, *, env, error_message):
    items = []
    page = 1
    sep = "&" if "?" in endpoint else "?"
    while True:
        batch = _run_gh_json(
            [f"{endpoint}{sep}per_page=100&page={page}"],
            env=env,
            error_message=error_message,
        )
        if not isinstance(batch, list):
            raise Refused(error_message)
        items.extend(batch)
        if len(batch) < 100:
            return items
        page += 1


@dataclass(frozen=True)
class WaitingHumanStatus:
    count: int | None
    limit: int
    notify: bool


def format_waiting_human_log(status):
    if status.count is None:
        return "waiting-human count=unavailable"
    notify = "true" if status.notify else "false"
    return f"waiting-human count={status.count} limit={status.limit} notify={notify}"


def check_waiting_human_limit(env=None):
    """Count Project 5 non-Merge Waiting Human items and report whether the notify threshold is reached."""
    environ = os.environ if env is None else env
    limit = _waiting_human_limit(environ)
    if environ.get("KOVAN_GITHUB_BROKER") and environ.get("KOVAN_PROJECT_GRAPHQL") != "1":
        return WaitingHumanStatus(count=None, limit=limit, notify=False)
    gh_env = _project_env(environ)
    count = 0
    cursor = None
    while True:
        try:
            payload = _run_gh_json(
                ["graphql", "--method", "POST", "--input", "-"],
                env=gh_env,
                input_data=json.dumps({"query": WAITING_HUMAN_QUERY, "variables": {"cursor": cursor}}),
                error_message="Waiting Human count unavailable",
            )
        except Refused:
            return WaitingHumanStatus(count=None, limit=limit, notify=False)
        if not isinstance(payload, dict) or payload.get("errors"):
            return WaitingHumanStatus(count=None, limit=limit, notify=False)
        project = ((payload.get("data") or {}).get("user") or {}).get("projectV2")
        items = (project or {}).get("items") if isinstance(project, dict) else None
        if not isinstance(items, dict) or not isinstance(items.get("nodes"), list):
            return WaitingHumanStatus(count=None, limit=limit, notify=False)
        for node in items["nodes"]:
            if not isinstance(node, dict) or node.get("isArchived"):
                continue
            status = (node.get("status") or {}).get("name")
            human_step = (node.get("humanStep") or {}).get("name")
            if status == WAITING_HUMAN_STATUS and human_step != EXCLUDED_HUMAN_STEP:
                count += 1
        page_info = items.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")
        if not cursor:
            return WaitingHumanStatus(count=None, limit=limit, notify=False)
    return WaitingHumanStatus(count=count, limit=limit, notify=count >= limit)


def read_board_status(repository, issue, env=None):
    """Read an issue's Project 5 state and status using board.sh."""
    environ = os.environ if env is None else env
    if environ.get("KOVAN_GITHUB_BROKER") and environ.get("KOVAN_PROJECT_GRAPHQL") != "1":
        raise Refused("issue status unavailable in broker mode")
    board_sh = Path(__file__).with_name("board.sh").resolve()
    try:
        result = subprocess.run(
            [
                "bash",
                "-c",
                'source "$1" && repository=$2 issue=$3 read_board_status',
                "_",
                str(board_sh),
                repository,
                str(issue),
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=GH_TIMEOUT_SECONDS,
            env=dict(environ),
        )
    except (OSError, subprocess.SubprocessError):
        raise Refused("issue status unavailable") from None
    row = result.stdout.strip()
    if not row:
        return None, None
    if "\n" in row or not BOARD_ROW_PATTERN.fullmatch(row):
        raise Refused("issue status unavailable")
    parts = row.split("|")
    # jq does not trim single-select option names, so strip surrounding space
    # before comparing a padded status such as " Waiting Human " to the gate.
    return parts[0], parts[4].strip()


def _check_status_value(status):
    if status == "Triage":
        raise Refused("issue is in Triage")
    if status == "In review":
        raise Refused("issue is in review")
    if status == WAITING_HUMAN_STATUS:
        raise Refused("issue is waiting on the human")


def check_issue_dispatchable(batch_name, repository, issue, env=None):
    """Apply the issue status, label, open-PR and claim gates before dispatch."""
    environ = os.environ if env is None else env
    gh_env = dict(environ)
    board_state, status = read_board_status(repository, issue, env=environ)
    if board_state == "CLOSED":
        raise Refused(f"issue #{issue} is closed")
    _check_status_value(status)

    issue_data = _run_gh_json(
        [f"repos/{repository}/issues/{issue}"],
        env=gh_env,
        error_message="issue metadata unavailable",
    )
    if not isinstance(issue_data, dict):
        raise Refused("issue metadata unavailable")
    if str(issue_data.get("state", "")).lower() != "open":
        raise Refused(f"issue #{issue} is closed")
    if not status:
        native = issue_data.get("status")
        status = native.get("name", "") if isinstance(native, dict) else ""
        _check_status_value(status)

    labels = {
        label["name"]
        for label in issue_data.get("labels", [])
        if isinstance(label, dict) and isinstance(label.get("name"), str)
    }
    if "executor:openhands" in labels:
        raise Refused("issue is queued for executor:openhands")

    if status == "In progress" or "in-progress" in labels:
        comments = _paginate_rest(
            f"repos/{repository}/issues/{issue}/comments",
            env=gh_env,
            error_message="issue claim comments unavailable",
        )
        claims = [
            comment["body"].splitlines()[0]
            for comment in comments
            if isinstance(comment, dict)
            and isinstance(comment.get("body"), str)
            and comment["body"].startswith("Claimed: Tezgah batch")
        ]
        expected_prefix = f"Claimed: Tezgah batch {batch_name} job "
        if not claims or not claims[-1].startswith(expected_prefix):
            raise Refused("issue is claimed by someone else")

    pulls = _paginate_rest(
        f"repos/{repository}/pulls?state=open",
        env=gh_env,
        error_message="open PR lookup unavailable",
    )
    branch_prefixes = (f"day/{issue}-", f"night/{issue}-")
    reference = re.compile(
        rf"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?|refs):?\s+#{issue}\b", re.I
    )
    for pr in pulls:
        if not isinstance(pr, dict):
            continue
        head = (pr.get("head") or {}).get("ref", "")
        body = pr.get("body") or ""
        if head.startswith(branch_prefixes) or reference.search(body):
            number = pr.get("number")
            raise Refused(f"issue #{issue} already has an open PR (#{number})")


def check_dispatch_gates(batch, issue, repository=DEFAULT_REPO, env=None, job_id=None):
    """Run all pre-dispatch board, status, claim and open-PR checks.

    The Waiting Human count is only reported after the job is admitted, so this
    returns it instead of logging it: the capacity gate still runs afterwards.
    """
    waiting_human = check_waiting_human_limit(env=env)
    check_issue_dispatchable(batch.directory.name, repository, issue, env=env)
    return waiting_human
