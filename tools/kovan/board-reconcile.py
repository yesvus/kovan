#!/usr/bin/env python3
"""Reconcile the Kovan project from GitHub pull requests."""

import argparse
from datetime import datetime, timedelta, timezone
from functools import lru_cache
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import NamedTuple

OWNER = "yesvus"
CORE_REPOS = ("ops", "birted", "titiz", "kule", "yesvus-landing", "birtedcom", "kovan")
EXCLUDED_REPOS = ()
ACTIVE = {"In progress", "In review"}
WAITING = "Waiting Human"
DONE = "Done"
CLOSED_STATES = {"MERGED", "CLOSED"}
HUMAN_MERGE_PATHS_FILE = Path(__file__).resolve().with_name("human-merge-paths.txt")
REFERENCE = re.compile(
    r"\b(?:refs|clos(?:e[sd]?|ing)|fix(?:e[sd])?|resolv(?:e[sd]?|ing))\s+"
    r"(?:(?P<repo>[\w.-]+/[\w.-]+))?#(?P<number>[1-9]\d*)\b", re.I
)
VERDICT = re.compile(r"^[ \t]*(?:\*\*)?Verdict:(?:\*\*)?[ \t]+(?:\*\*)?(LGTM|Comments)(?:\*\*)?[ \t]*$", re.M)
REVIEWED_HEAD = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?(?:\*\*)?Reviewed[ \t]+head(?:\*\*)?:(?:\*\*)?[ \t]*`?([0-9a-fA-F]{7,40})`?(?:[ \t].*|[ \t]*)$",
    re.I,
)
OWNER_ACTION = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?(?:\[ \][ \t]+|(?:\*\*)?Owner action:(?:\*\*)?[ \t]*.*?)?"
    r"(?P<marker>\*\*|__|`|\b)before merge:(?P=marker)[ \t]*(?P<action>.*)", re.I,
)
DONE_ON_HEAD = re.compile(r"\(done on ([0-9a-f]{7,40})\)", re.I)


class Action(NamedTuple):
    kind: str
    target: str
    content_id: str
    value: str = ""


def key(item):
    return f"{item['repository']['nameWithOwner'].lower()}#{item['number']}"


def initial_status(pr):
    return "In progress" if pr["isDraft"] else "In review"


def is_core_issue(issue):
    repo = issue["repository"]["nameWithOwner"].lower()
    return repo in {f"{OWNER}/{name}".lower() for name in CORE_REPOS}


def markdown(body):
    return re.sub(r"<!--.*?-->|^[ \t]*(?:`{3,}|~{3,}).*?^[ \t]*(?:`{3,}|~{3,})[^\n]*",
                  "", body.replace("\r\n", "\n"), flags=re.M | re.S)


def load_human_merge_paths(path=HUMAN_MERGE_PATHS_FILE):
    patterns = []
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            patterns.append(line)
    return tuple(patterns)


HUMAN_MERGE_PATTERNS = load_human_merge_paths()


def _normalize_path(raw):
    path = raw.strip().replace("\\", "/")
    while path.startswith("./"):
        path = path[2:]
    return path.lstrip("/")


@lru_cache(maxsize=256)
def _glob_to_regex(pattern):
    parts = []
    i = 0
    n = len(pattern)
    while i < n:
        if pattern[i:i + 3] == "**/":
            parts.append("(?:.+/)?")
            i += 3
        elif pattern[i:i + 2] == "**":
            parts.append(".+")
            i += 2
        elif pattern[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(pattern[i]))
            i += 1
    return re.compile("^" + "".join(parts) + "$")


def matches_human_merge_path(file_path, patterns=None):
    normalized = _normalize_path(file_path)
    active_patterns = HUMAN_MERGE_PATTERNS if patterns is None else patterns
    return any(_glob_to_regex(pattern).match(normalized) for pattern in active_patterns)


def needs_human_merge(files, labels=(), patterns=None):
    label_names = {
        label["name"] if isinstance(label, dict) else label
        for label in labels
    }
    if "risk:critical" in label_names:
        return True
    for item in files:
        path = item["path"] if isinstance(item, dict) else item
        if matches_human_merge_path(path, patterns):
            return True
    return False


def owner_action_section(body):
    section = re.search(r"^##\s+Owner action[ \t]*\n(.*?)(?=^#{1,2}[ \t]|\Z)",
                        body, flags=re.M | re.S | re.I)
    return section[1] if section else ""


def owner_action(body, head_oid=None):
    for line in owner_action_section(body).splitlines():
        match = OWNER_ACTION.match(line)
        if not match:
            continue
        action = re.split(r"\s+(?:and/or\s+|and\s+)?after merge:", match["action"], flags=re.I)[0]
        if head_oid and any(head_oid.lower().startswith(sha.lower())
                            for sha in DONE_ON_HEAD.findall(action)):
            continue
        if action.strip().strip(".*_").lower() not in {"", "none", "n/a", "[action]"}:
            return True
    return False


def reviewed_head_matches(body, head_oid):
    if not head_oid:
        return False
    section = owner_action_section(body)
    if not section:
        return False
    head = head_oid.lower()
    for line in section.splitlines():
        match = REVIEWED_HEAD.match(line)
        if match and head.startswith(match[1].lower()):
            return True
    return False


def human_step(pr):
    # A missing required check has no check context. GitHub's merge state
    # supplies the additional gate for missing checks and merge blockers.
    if pr["isDraft"] or pr.get("mergeStateStatus") not in {"CLEAN", "UNSTABLE"}:
        return None
    if not has_titiz_review(pr) or not checks_green(pr.get("checks") or []):
        return None
    threads = pr.get("reviewThreads")
    if threads is None or any(not thread["isResolved"] for thread in threads):
        return None
    body = markdown(pr.get("body") or "")
    if not reviewed_head_matches(body, pr.get("headRefOid")):
        return None
    labels = pr.get("labels") or []
    if any((label["name"] if isinstance(label, dict) else label) == "risk:critical"
           for label in labels):
        return "Decision"
    if needs_human_merge(pr.get("files") or [], labels) or owner_action(body, pr.get("headRefOid")):
        return "Merge"
    return None


def plan(board, prs, issues):
    actions = []
    statuses = {cid: card["status"] for cid, card in board["cards"].items()}
    cards = board["cards"]
    open_prs = [pr for pr in prs if pr.get("state", "OPEN") == "OPEN"]
    closed_prs = {pr["id"]: pr for pr in prs if pr.get("state") in CLOSED_STATES}

    for pr in open_prs:
        cid = pr["id"]
        if cid not in cards:
            status = initial_status(pr)
            actions.extend([Action("ADD", key(pr), cid),
                            Action("MOVE", key(pr), cid, status)])
            statuses[cid] = status

    # Ready PRs take precedence over drafts, and open PRs over finished ones.
    linked_issues = {status: set() for status in ("In review", "In progress", "Backlog", "Todo")}
    for pr in prs:
        card = cards.get(pr["id"], {})
        if card.get("isArchived"):
            continue
        if pr["id"] in closed_prs:
            # A PR already reconciled to Done must not affect a later dispatch.
            if card.get("status") == DONE:
                continue
            desired = "Backlog" if pr["state"] == "MERGED" else "Todo"
        else:
            desired = initial_status(pr)
        links = linked_issues[desired]
        links.update(key(issue) for issue in pr.get("closing", []))
        for match in REFERENCE.finditer(markdown(pr.get("body") or "")):
            repo = match["repo"] or pr["repository"]["nameWithOwner"]
            links.add(f"{repo.lower()}#{match['number']}")
    core_issues = [issue for issue in issues if is_core_issue(issue)]
    for issue in core_issues:
        cid, target = issue["id"], key(issue)
        card = cards[cid]
        if statuses[cid] not in ACTIVE or card["isArchived"] or card.get("state") == "CLOSED":
            continue
        desired = next((status for status, links in linked_issues.items() if target in links), None)
        if desired is not None and statuses[cid] != desired:
            actions.append(Action("MOVE", target, cid, desired))
            statuses[cid] = desired

    for pr in open_prs:
        cid = pr["id"]
        card = cards.get(cid, {})
        if card.get("isArchived"):
            continue
        desired = initial_status(pr)
        if statuses[cid] in ACTIVE and statuses[cid] != desired:
            actions.append(Action("MOVE", key(pr), cid, desired))
            statuses[cid] = desired
        if statuses[cid] in {None, "In review", WAITING}:
            step = human_step(pr)
            if step:
                if OWNER not in pr["assignees"]:
                    actions.append(Action("ASSIGN", key(pr), cid, OWNER))
                if card.get("human_step") != step:
                    actions.append(Action("FIELD", key(pr), cid, step))
                if statuses[cid] != WAITING:
                    actions.append(Action("MOVE", key(pr), cid, WAITING))
                    statuses[cid] = WAITING
            elif statuses[cid] == WAITING:
                actions.append(Action("MOVE", key(pr), cid, desired))
                statuses[cid] = desired
        if statuses[cid] != WAITING and OWNER in pr["assignees"]:
            actions.append(Action("UNASSIGN", key(pr), cid, OWNER))

    for cid, card in cards.items():
        if card.get("isArchived"):
            continue
        if card.get("state") in CLOSED_STATES or cid in closed_prs:
            target = key(closed_prs[cid]) if cid in closed_prs else card["target"]
            current_assignees = closed_prs[cid]["assignees"] if cid in closed_prs else card.get("assignees", [])
            if statuses[cid] != DONE:
                actions.append(Action("MOVE", target, cid, DONE))
                statuses[cid] = DONE
            if OWNER in current_assignees:
                actions.append(Action("UNASSIGN", target, cid, OWNER))

    for item, status in [(issue, "Triage") for issue in core_issues] + [
        (pr, initial_status(pr)) for pr in open_prs
    ]:
        cid = item["id"]
        if statuses.get(cid, "") is None and not cards[cid]["isArchived"]:
            actions.append(Action("MOVE", key(item), cid, status))
    return actions


def waiting_human_count(cards):
    return sum(
        1 for card in cards.values()
        if card.get("status") == WAITING and not card.get("isArchived")
    )


def report(board, prs, issues, actions, now):
    cards = {cid: dict(card) for cid, card in board["cards"].items()}
    pr_assignees = {pr["id"]: pr["assignees"] for pr in prs}
    for action in actions:
        kind, target, cid, value = action
        card = cards.setdefault(cid, {"target": target, "assignees": pr_assignees.get(cid, [])})
        if kind == "MOVE":
            card["status"] = value
        elif kind == "FIELD":
            card["human_step"] = value
        elif kind == "ASSIGN":
            card["assignees"] = [*card["assignees"], value]
        elif kind == "UNASSIGN":
            card["assignees"] = [user for user in card["assignees"] if user != value]
    yield f"Waiting Human count: {waiting_human_count(cards)}"
    for card in cards.values():
        if card.get("status") == WAITING and not card.get("isArchived"):
            missing = []
            if not card.get("human_step"):
                missing.append("Human step")
            if OWNER not in card["assignees"]:
                missing.append(f"{OWNER} assignee")
            if missing:
                yield f"{card['target']}: Waiting Human missing {', '.join(missing)}"
    for issue in issues:
        if not is_core_issue(issue) and not cards.get(issue["id"], {}).get("isArchived"):
            yield f"{key(issue)}: issue outside core repositories"
    for pr in prs:
        if pr.get("state", "OPEN") != "OPEN":
            continue
        card = cards[pr["id"]]
        if card.get("isArchived"):
            continue
        status = card.get("status")
        if status == "In review" and now - max(timestamp(pr["updatedAt"]), timestamp(pr["committedAt"])) >= timedelta(hours=24):
            yield f"{key(pr)}: In review without activity for 24 h"
        if status == "In progress" and now - timestamp(pr["committedAt"]) > timedelta(hours=2):
            yield f"{key(pr)}: In progress without a commit for more than 2 h"


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class APIError(Exception):
    pass


def gh_json(operation, args, **kwargs):
    try:
        result = subprocess.run(
            ["gh", "api", *args], capture_output=True, text=True, check=True, **kwargs,
        )
        return json.loads(result.stdout)
    except subprocess.CalledProcessError as exc:
        raise APIError(f"{operation}: gh api exited {exc.returncode}: {(exc.stderr or exc.stdout).strip()}") from exc
    except (OSError, ValueError) as exc:
        raise APIError(f"{operation}: {exc}") from exc


def graphql(operation, query, **variables):
    # Keep GraphQL values out of the command line and pass them as JSON.
    payload = gh_json(operation, ["graphql", "--method", "POST", "--input", "-"],
                      input=json.dumps({"query": query, "variables": variables}))
    if payload.get("errors") or not payload.get("data"):
        detail = "; ".join(error["message"] for error in payload.get("errors", []))
        raise APIError(f"{operation}: {detail or 'missing response data'}")
    return payload["data"]


def connection(operation, node_id, typename, field, selection, arguments=""):
    query = f"""query($id: ID!, $cursor: String) {{
      node(id: $id) {{ __typename ... on {typename} {{
        {field}(first: 100, after: $cursor{arguments}) {{
          nodes {{ {selection} }} pageInfo {{ hasNextPage endCursor }}
        }}
      }} }}
    }}"""
    cursor = None
    while True:
        node = graphql(operation, query, id=node_id, cursor=cursor)["node"]
        if node is None or field not in node:
            raise APIError(f"{operation}: no accessible {typename} node")
        page = node[field]
        if page is None:
            raise APIError(f"{operation}: no accessible {field} connection")
        yield from page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]


IDENTITY = "id number repository { nameWithOwner }"
ASSIGNEES = "assignees(first: 100) { nodes { login } }"


def assignees(content):
    return [user["login"].lower() for user in content.get("assignees", {}).get("nodes", [])]


def fetch_board():
    metadata = graphql("look up Project 5", """query {
      user(login: "yesvus") { id projectV2(number: 5) { id } }
    }""")["user"]
    if not metadata or not metadata["projectV2"]:
        raise APIError("look up Project 5: project is inaccessible")
    project = metadata["projectV2"]["id"]
    fields = {field["name"]: field for field in connection(
        "read Project 5 fields", project, "ProjectV2", "fields",
        "... on ProjectV2SingleSelectField { id name options { id name } }",
    ) if "name" in field}
    for name, options in {
        "Status": ACTIVE | {"Backlog", WAITING, "Triage", DONE},
        "Human step": {"Merge", "Decision"},
    }.items():
        if name not in fields or options - {option["name"] for option in fields[name]["options"]}:
            raise APIError(f"read Project 5 fields: missing {name} field or required options")
    cards, issues = {}, []
    for item in connection("read Project 5 items", project, "ProjectV2", "items", f"""
        id isArchived
        status: fieldValueByName(name: "Status") {{ ... on ProjectV2ItemFieldSingleSelectValue {{ name }} }}
        step: fieldValueByName(name: "Human step") {{ ... on ProjectV2ItemFieldSingleSelectValue {{ name }} }}
        content {{
          ... on Issue {{ {IDENTITY} {ASSIGNEES} issueState: state subIssues(first: 1) {{ totalCount }} }}
          ... on PullRequest {{ {IDENTITY} {ASSIGNEES} state body }}
          ... on DraftIssue {{ id title {ASSIGNEES} }}
        }}
    """):
        content = item["content"] or {}
        cid = content.get("id", item["id"])
        cards[cid] = {
            "id": item["id"], "isArchived": item["isArchived"],
            "target": key(content) if "number" in content else content.get("title", item["id"]),
            "status": (item["status"] or {}).get("name"),
            "human_step": (item["step"] or {}).get("name"),
            "assignees": assignees(content),
            "state": content.get("issueState") if "subIssues" in content else content.get("state"),
        }
        if "subIssues" in content:
            issues.append(dict(content, state=content["issueState"]))
        elif cards[cid]["state"] in CLOSED_STATES and not item["isArchived"] and cards[cid]["status"] != DONE:
            cards[cid]["pr"] = content
    return {"id": project, "owner_id": metadata["id"], "fields": fields, "cards": cards}, issues


def has_titiz_review(pr):
    for review in reversed(pr.get("reviews", [])):
        if ("titiz" in (review["author"] or {}).get("login", "").lower()
                and (review["commit"] or {}).get("oid") == pr["headRefOid"]
                and review["state"] in {"APPROVED", "COMMENTED", "CHANGES_REQUESTED", "DISMISSED"}):
            return (review["state"] in {"APPROVED", "COMMENTED"}
                    and bool(VERDICT.search(markdown(review.get("body") or ""))))
    return False


def checks_green(contexts):
    return all(
        check.get("state") == "SUCCESS"
        or (check.get("status") == "COMPLETED"
            and check.get("conclusion") in {"SUCCESS", "NEUTRAL", "SKIPPED"})
        for check in contexts if check["isRequired"]
    )


def fetch_review(pr):
    cid, target = pr["id"], key(pr)
    pr["reviews"] = list(connection(f"{target} reviews", cid, "PullRequest", "reviews",
                                   "author { login } commit { oid } state body"))
    pr["reviewThreads"] = list(connection(f"{target} review threads", cid, "PullRequest",
                                          "reviewThreads", "isResolved"))
    if not has_titiz_review(pr) or any(not thread["isResolved"] for thread in pr["reviewThreads"]):
        return
    pr["files"] = list(connection(f"{target} changed files", cid, "PullRequest", "files", "path"))
    rollup = pr["rollup"]
    if rollup:
        pr["checks"] = list(connection(
            f"{target} head checks", rollup["id"], "StatusCheckRollup", "contexts", f"""
            ... on RequirableByPullRequest {{ isRequired(pullRequestId: {json.dumps(cid)}) }}
            ... on CheckRun {{ status conclusion }}
            ... on StatusContext {{ state }}
        """))


def discover_repos():
    query = f"""query($cursor: String) {{
      repositoryOwner(login: {json.dumps(OWNER)}) {{
        repositories(first: 100, after: $cursor, ownerAffiliations: OWNER, isFork: false) {{
          pageInfo {{ hasNextPage endCursor }}
          nodes {{ name isArchived }}
        }}
      }}
    }}"""
    repos = []
    cursor = None
    while True:
        owner = graphql(f"list {OWNER} repositories", query, cursor=cursor)["repositoryOwner"]
        if owner is None:
            raise APIError(f"list {OWNER} repositories: owner is inaccessible")
        page = owner["repositories"]
        repos.extend(node["name"] for node in page["nodes"]
                     if not node["isArchived"] and node["name"] not in EXCLUDED_REPOS)
        if not page["pageInfo"]["hasNextPage"]:
            return repos
        cursor = page["pageInfo"]["endCursor"]


def fetch_prs(board, repos):
    prs = []
    for card in board["cards"].values():
        if "pr" not in card:
            continue
        pr = dict(card["pr"], assignees=card["assignees"])
        pr["closing"] = list(connection(f"{key(pr)} closing issues", pr["id"], "PullRequest",
                                        "closingIssuesReferences", IDENTITY))
        prs.append(pr)
    for repo in repos:
        repository = graphql(f"look up {OWNER}/{repo}", """query($name: String!) {
          repository(owner: "yesvus", name: $name) { id }
        }""", name=repo)["repository"]
        if not repository:
            raise APIError(f"look up {OWNER}/{repo}: repository is inaccessible")
        for pr in connection(f"{OWNER}/{repo} open PRs", repository["id"],
                             "Repository", "pullRequests", f"""
            {IDENTITY} {ASSIGNEES} body isDraft createdAt updatedAt headRefOid mergeStateStatus
            labels(first: 100) {{ nodes {{ name }} pageInfo {{ hasNextPage }} }}
            commits(last: 1) {{ nodes {{ commit {{ oid committedDate statusCheckRollup {{ id }} }} }} }}
        """, ", states: OPEN"):
            target = key(pr)
            pr["closing"] = list(connection(f"{target} closing issues", pr["id"], "PullRequest",
                                            "closingIssuesReferences", IDENTITY))
            commits = pr["commits"]["nodes"]
            head = commits[0]["commit"] if commits else {}
            pr.update(committedAt=head.get("committedDate", pr["createdAt"]),
                      rollup=head.get("statusCheckRollup"), assignees=assignees(pr))
            card = board["cards"].get(pr["id"], {})
            if (not pr["isDraft"] and not card.get("isArchived")
                    and (card.get("status") is None or card["status"] in ACTIVE | {WAITING})
                    and pr["mergeStateStatus"] in {"CLEAN", "UNSTABLE"}
                    and head.get("oid") == pr["headRefOid"]):
                labels = pr["labels"]["nodes"]
                if pr["labels"]["pageInfo"]["hasNextPage"]:
                    labels = connection(f"{target} labels", pr["id"], "PullRequest", "labels", "name")
                pr["labels"] = list(labels)
                fetch_review(pr)
            prs.append(pr)
    return prs


def mutate(action, name, selection, **values):
    operation = f"{action.kind} {action.target}"
    result = graphql(operation, f"""
      mutation($input: {name[0].upper() + name[1:]}Input!) {{
        {name}(input: $input) {{ {selection} }}
      }}
    """, input=values).get(name)
    if result is None:
        raise APIError(f"{operation}: missing mutation result")
    return result


def apply(board, actions):
    project = board["id"]
    item_ids = {cid: card["id"] for cid, card in board["cards"].items()}
    for action in actions:
        kind, _, cid, value = action
        if kind == "ADD":
            result = mutate(action, "addProjectV2ItemById", "item { id }",
                            projectId=project, contentId=cid)
            item_ids[cid] = result["item"]["id"]
        elif kind == "ASSIGN":
            mutate(action, "addAssigneesToAssignable", "assignable { __typename }",
                   assignableId=cid, assigneeIds=[board["owner_id"]])
        elif kind == "UNASSIGN":
            mutate(action, "removeAssigneesFromAssignable", "assignable { __typename }",
                   assignableId=cid, assigneeIds=[board["owner_id"]])
        else:
            field = board["fields"]["Status" if kind == "MOVE" else "Human step"]
            option = next(option["id"] for option in field["options"] if option["name"] == value)
            mutate(action, "updateProjectV2ItemFieldValue", "projectV2Item { id }",
                   projectId=project, itemId=item_ids[cid], fieldId=field["id"],
                   value={"singleSelectOptionId": option})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="print the plan without writing to GitHub")
    parser.add_argument("--repos", metavar="A,B", help=f"override repository discovery for {OWNER}")
    args = parser.parse_args(argv)
    if args.repos is not None:
        repos = [repo.strip() for repo in args.repos.split(",")]
        if not all(re.fullmatch(r"[\w.-]+", repo) for repo in repos):
            parser.error("--repos requires comma-separated repository names")
        repos = list(dict.fromkeys(repos))
    try:
        board, issues = fetch_board()
        prs = fetch_prs(board, discover_repos() if args.repos is None else repos)
        actions = plan(board, prs, issues)
        for action in actions:
            print(f"{action.kind} {action.target} {action.value}".rstrip())
        if not args.dry_run:
            apply(board, actions)
        print("REPORT")
        for line in report(board, prs, issues, actions, datetime.now(timezone.utc)):
            print(line)
    except APIError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
