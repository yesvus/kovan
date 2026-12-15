#!/usr/bin/env bash
# Collect PR timeline timestamps via GitHub REST API (`gh api` only) for tools/kovan/stats.py --github-data.
set -euo pipefail

usage() {
    cat >&2 <<'EOF'
Usage: fetch-pr-timeline.sh [--repo OWNER/REPO] [--out FILE] [--prs-file FILE] [PR_NUMBER_OR_URL ...]

Fetches PR created_at, checks_completed_at, independent_review_at,
orchestrator_action_at, owner_wait_started_at/ended_at, and merged_at
using GitHub REST API calls (`gh api` only; no GraphQL, no `gh pr`).

Set KOVAN_REQUIRED_CHECKS to the base branch's check run names, separated by
newlines or semicolons. Commas within names are preserved. When configured,
checks_completed_at is null unless every required check is present and
completed on the PR head. When unset or empty, the script warns and uses the
latest completion timestamp once all check runs on the PR head are complete.
EOF
}

REPO="${KOVAN_REPO:-yesvus/ops}"
OUT_FILE=""
PRS_FILE=""
PR_ARGS=()

while [[ $# -gt 0 ]]; do
    case "$1" in
        --repo)
            REPO="$2"
            shift 2
            ;;
        --out)
            OUT_FILE="$2"
            shift 2
            ;;
        --prs-file)
            PRS_FILE="$2"
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        -*)
            echo "Unknown option: $1" >&2
            usage
            exit 2
            ;;
        *)
            PR_ARGS+=("$1")
            shift
            ;;
    esac
done

if [[ -n "$PRS_FILE" ]]; then
    while IFS= read -r line; do
        line="${line#"${line%%[![:space:]]*}"}"
        line="${line%"${line##*[![:space:]]}"}"
        [[ -n "$line" && "$line" != \#* ]] && PR_ARGS+=("$line")
    done < "$PRS_FILE"
fi

if [[ ${#PR_ARGS[@]} -eq 0 ]]; then
    echo "No PR numbers or URLs provided." >&2
    usage
    exit 2
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
RECORDS_DIR="$TMP_DIR/records"
mkdir -p "$RECORDS_DIR"

idx=0
for raw in "${PR_ARGS[@]}"; do
    pr_repo="$REPO"
    pr_num="$raw"
    if [[ "$raw" =~ ^https?://[^/]+/([^/]+/[^/]+)/pull/([0-9]+) ]]; then
        pr_repo="${BASH_REMATCH[1]}"
        pr_num="${BASH_REMATCH[2]}"
    elif [[ "$raw" =~ ^#?([0-9]+)$ ]]; then
        pr_num="${BASH_REMATCH[1]}"
    else
        echo "Skipping unrecognized PR reference: $raw" >&2
        continue
    fi

    pr_dir="$RECORDS_DIR/$(printf '%04d' "$idx")"
    mkdir -p "$pr_dir"
    idx=$((idx + 1))

    gh api "repos/${pr_repo}/pulls/${pr_num}" > "$pr_dir/pr.json"
    head_sha="$(python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print((d.get("head") or {}).get("sha") or "")' "$pr_dir/pr.json")"
    if [[ -n "$head_sha" ]]; then
        gh api --paginate --slurp "repos/${pr_repo}/commits/${head_sha}/check-runs?per_page=100" > "$pr_dir/checks.json"
    else
        printf '[{"check_runs":[]}]\n' > "$pr_dir/checks.json"
    fi
    gh api --paginate --slurp "repos/${pr_repo}/pulls/${pr_num}/reviews?per_page=100" > "$pr_dir/reviews.json"
    gh api --paginate --slurp "repos/${pr_repo}/issues/${pr_num}/events?per_page=100" > "$pr_dir/events.json"
done

python3 - "$RECORDS_DIR" "$OUT_FILE" <<'PY'
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

records_dir = Path(sys.argv[1])
out_file = sys.argv[2]

OWNER_WAIT_LABELS = {"owner-decision"}
ORCHESTRATOR_LOGINS = {"yesvus-orchestrator", "yesvus-orchestrator[bot]"}
REQUIRED_CHECKS = {
    name.strip()
    for name in os.environ.get("KOVAN_REQUIRED_CHECKS", "").replace(";", "\n").splitlines()
    if name.strip()
}
if not REQUIRED_CHECKS:
    print("Warning: KOVAN_REQUIRED_CHECKS is unset or empty. Using all check runs.", file=sys.stderr)


def flatten_pages(path):
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list) and raw and isinstance(raw[0], list):
        return [item for page in raw for item in page]
    return raw if isinstance(raw, list) else []


def flatten_check_runs(path):
    raw = json.loads(path.read_text(encoding="utf-8"))
    pages = raw if isinstance(raw, list) else [raw]
    runs = []
    for page in pages:
        if isinstance(page, dict) and isinstance(page.get("check_runs"), list):
            runs.extend(run for run in page["check_runs"] if isinstance(run, dict))
    return runs


def is_independent_reviewer(login):
    lower = (login or "").lower()
    return "titiz" in lower or "coderabbit" in lower


prs = []
for pr_dir in sorted(records_dir.iterdir()):
    if not pr_dir.is_dir():
        continue
    pr = json.loads((pr_dir / "pr.json").read_text(encoding="utf-8"))
    head_sha = (pr.get("head") or {}).get("sha")
    check_runs = flatten_check_runs(pr_dir / "checks.json")
    reviews = flatten_pages(pr_dir / "reviews.json")
    events = flatten_pages(pr_dir / "events.json")

    pr_author = ((pr.get("user") or {}).get("login") or "").lower()
    checks_completed_at = None
    if REQUIRED_CHECKS:
        required_runs = [run for run in check_runs if run.get("name") in REQUIRED_CHECKS]
        if {run["name"] for run in required_runs} == REQUIRED_CHECKS and all(
            run.get("status") == "completed" and run.get("completed_at") for run in required_runs
        ):
            checks_completed_at = max(run["completed_at"] for run in required_runs)
    elif all(run.get("status") == "completed" for run in check_runs):
        checks_completed_at = max(
            (run["completed_at"] for run in check_runs if run.get("completed_at")), default=None,
        )

    independent_times = []
    fallback_review_times = []
    orchestrator_times = []
    for review in reviews:
        if not isinstance(review, dict):
            continue
        submitted = review.get("submitted_at")
        login = ((review.get("user") or {}).get("login") or "")
        if not submitted:
            continue
        if login.lower() in ORCHESTRATOR_LOGINS:
            orchestrator_times.append(submitted)
            continue
        # Use the final PR head also for merged PRs. The merge commit can have a different SHA.
        if not head_sha or review.get("commit_id") != head_sha:
            continue
        if is_independent_reviewer(login):
            independent_times.append(submitted)
        elif login.lower() != pr_author:
            fallback_review_times.append(submitted)

    independent_review_at = (
        min(independent_times) if independent_times
        else (min(fallback_review_times) if fallback_review_times else None)
    )
    orchestrator_action_at = min(orchestrator_times) if orchestrator_times else None

    owner_wait_starts = []
    owner_wait_ends = []
    for event in events:
        if not isinstance(event, dict):
            continue
        name = event.get("event")
        label_name = ((event.get("label") or {}).get("name") or "")
        created = event.get("created_at")
        if not created:
            continue
        if name == "labeled" and label_name in OWNER_WAIT_LABELS:
            owner_wait_starts.append(created)
        elif name == "unlabeled" and label_name in OWNER_WAIT_LABELS:
            owner_wait_ends.append(created)
        elif name == "labeled" and label_name == "approved":
            owner_wait_ends.append(created)

    owner_wait_started_at = min(owner_wait_starts) if owner_wait_starts else None
    owner_wait_ended_at = None
    if owner_wait_started_at is not None:
        after = [stamp for stamp in owner_wait_ends if stamp >= owner_wait_started_at]
        owner_wait_ended_at = min(after) if after else pr.get("merged_at")

    prs.append({
        "pr": pr.get("html_url"),
        "number": pr.get("number"),
        "created_at": pr.get("created_at"),
        "checks_completed_at": checks_completed_at,
        "independent_review_at": independent_review_at,
        "orchestrator_action_at": orchestrator_action_at,
        "owner_wait_started_at": owner_wait_started_at,
        "owner_wait_ended_at": owner_wait_ended_at,
        "merged_at": pr.get("merged_at"),
    })

prs.sort(key=lambda item: (item.get("number") or 0, item.get("pr") or ""))
rendered = json.dumps({"schema_version": 1, "prs": prs}, sort_keys=True, indent=2) + "\n"

if out_file:
    dest = Path(out_file)
    dest.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=dest.parent, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            stream.write(rendered)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)
else:
    sys.stdout.write(rendered)
PY
