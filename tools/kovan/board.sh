#!/usr/bin/env bash
# Board status, draft PR lifecycle, and claim cleanup for run-job.sh.
# The sourcing runner provides the job and PR state.
# shellcheck disable=SC2154

board_gh() (
  # Keep the token assignment out of shell traces.
  set +x
  if [[ -n ${KOVAN_PROJECT_TOKEN:-} ]]; then
    GH_TOKEN="$KOVAN_PROJECT_TOKEN" gh api graphql "$@"
  elif [[ -z ${KOVAN_GITHUB_BROKER:-} ]]; then
    gh api graphql "$@"
  else
    printf 'Project 5 GraphQL in broker mode requires KOVAN_PROJECT_TOKEN\n' >&2
    return 1
  fi
)

read_board_status() {
  # GraphQL and jq expand their own variables.
  # shellcheck disable=SC2016
  board_gh --paginate -f owner="${repository%/*}" -f repo="${repository#*/}" -F number="$issue" -f query='
    query($owner: String!, $repo: String!, $number: Int!, $endCursor: String) {
      repository(owner: $owner, name: $repo) {
        issue(number: $number) {
          state
          projectItems(first: 100, after: $endCursor) {
            pageInfo { hasNextPage endCursor }
            nodes {
              id
              project {
                id number owner { ... on User { login } ... on Organization { login } }
                field(name: "Status") { ... on ProjectV2SingleSelectField { id options { id name } } }
              }
              fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
            }
          }
        }
      }
    }' --jq '
    .data.repository.issue as $issue | ($issue.projectItems.nodes // [])[] |
    select(.project.number == 5 and .project.owner.login == "yesvus" and .project.field.id != null) |
    [$issue.state, .id, .project.id, .project.field.id, (.fieldValueByName.name // ""),
     ((.project.field.options // [])[] | "\(.name)=\(.id)")] | join("|")'
}

# Load the issue's Project 5 card, recording a read failure for the runner.
load_board_row() {
  local board_row
  if board_row=$(read_board_status 2> "$claim_log"); then
    if [[ -n "$board_row" ]]; then
      IFS='|' read -r _ board_item board_project board_field status board_options <<< "$board_row"
    fi
  else
    board_lookup_failed=1
    st "WARN failed to read Project 5 item for $repository#$issue"
  fi
}

# Load the issue's board row where the install can read Project 5. A broker
# install without the project token cannot, so skip the claim rather than
# guess the issue status from the native field.
load_board_row_for_claim() {
  if [[ -z ${KOVAN_GITHUB_BROKER:-} || ${KOVAN_PROJECT_GRAPHQL:-} == 1 ]]; then
    load_board_row
  fi
  if [[ -n ${KOVAN_GITHUB_BROKER:-} && ${KOVAN_PROJECT_GRAPHQL:-} == 1 ]] &&
    (( ${board_lookup_failed:-0} )); then
    st "SKIP issue status unavailable"
    record no_change claim || st "WARN outcome record failed"
    exit 0
  fi
}

skip_triage_claim() {
  [[ ${1:-} == Triage ]] || return 0
  st "SKIP triage"
  record no_change claim || st "WARN outcome record failed"
  exit 0
}

write_board_status() {
  local status=$1 item_id=${2:-$board_item} option response
  local -a options
  IFS='|' read -r -a options <<< "$board_options"
  for option in "${options[@]}"; do
    [[ ${option%%=*} == "$status" ]] || continue
    if [[ -n ${KOVAN_GITHUB_BROKER:-} ]]; then
      printf 'Using gh GraphQL for Project 5 status (unavailable through kgh)\n' >> "$d/report.log"
    fi
    # shellcheck disable=SC2016
    response=$(board_gh -f project="$board_project" -f item="$item_id" -f field="$board_field" \
      -f option="${option#*=}" -f query='
      mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {
        updateProjectV2ItemFieldValue(input: {
          projectId: $project, itemId: $item, fieldId: $field, value: { singleSelectOptionId: $option }
        }) { projectV2Item { id } }
      }' 2>/dev/null) || return 1
    mutation_id updateProjectV2ItemFieldValue projectV2Item.id "$item_id" <<< "$response" >/dev/null
    return
  done
  return 1
}

# Mutations can return errors with HTTP 200. Verify the returned object before
# making any dependent change.
mutation_id() {
  python3 -I -c '
import json
import sys

response = json.load(sys.stdin)
value = response["data"][sys.argv[1]]
for key in sys.argv[2].split("."):
    value = value[key]
if response.get("errors") or not isinstance(value, str) or not value:
    sys.exit(1)
if len(sys.argv) == 4 and value != sys.argv[3]:
    sys.exit(1)
print(value)
' "$@" 2>/dev/null
}

add_board_item() {
  local response error item rc=0
  # shellcheck disable=SC2016
  response=$(board_gh -f project="$board_project" -f content="$1" -f query='
    mutation($project: ID!, $content: ID!) {
      addProjectV2ItemById(input: {projectId: $project, contentId: $content}) {
        item { id }
      }
    }' 2> "$d/board-add.err") || rc=$?
  error=$(cat "$d/board-add.err" 2>/dev/null)
  rm -f "$d/board-add.err"
  [[ -z "$error" ]] || printf '%s\n' "$error" >> "$d/report.log"
  if (( rc == 0 )) && item=$(mutation_id addProjectV2ItemById item.id <<< "$response"); then
    printf '%s\n' "$item"
    return 0
  fi
  # The add may have failed after creating the card, or another writer may
  # have added the same content. Reuse an existing Project 5 card if there is
  # one; otherwise the add failure stands.
  # GitHub caps the number of projects per item well below 100, so the lookup
  # does not need pagination.
  # shellcheck disable=SC2016
  item=$(board_gh -f content="$1" -f query='
    query($content: ID!) {
      node(id: $content) {
        ... on PullRequest { projectItems(first: 100) { nodes { id project { id } } } }
        ... on Issue { projectItems(first: 100) { nodes { id project { id } } } }
      }
    }' --jq "[.data.node.projectItems.nodes[]? | select(.project.id == \"$board_project\") | .id][0] // empty" \
    2>> "$d/report.log") || return 1
  [[ -n "$item" ]] || return 1
  printf '%s\n' "$item"
}

add_board_pr() { add_board_item "$draft_node"; }

remove_board_item() {
  local response
  # shellcheck disable=SC2016
  response=$(board_gh -f project="$board_project" -f item="$1" -f query='
    mutation($project: ID!, $item: ID!) {
      deleteProjectV2Item(input: {projectId: $project, itemId: $item}) {
        deletedItemId
      }
    }' 2>> "$d/report.log") || return
  mutation_id deleteProjectV2Item deletedItemId "$1" <<< "$response" >/dev/null
}

read_board_project() {
  local project_row
  # The issue card may already be gone when resuming an existing draft.
  # shellcheck disable=SC2016
  project_row=$(board_gh -f query='
    query {
      user(login: "yesvus") {
        projectV2(number: 5) {
          id
          field(name: "Status") { ... on ProjectV2SingleSelectField { id options { id name } } }
        }
      }
    }' --jq '
      .data.user.projectV2 | select(.id != null and .field.id != null) |
      [.id, .field.id, (.field.options[] | "\(.name)=\(.id)")] | join("|")
    ' 2>> "$d/report.log") && [[ -n "$project_row" ]] || return 1
  IFS='|' read -r board_project board_field board_options <<< "$project_row"
}

swap_board_cards() {
  board_swap_failed=
  if [[ -z "${board_project:-}" ]] && ! read_board_project; then
    board_swap_failed="project lookup"
    return 1
  fi
  if [[ -z "$board_item" && -n "${reuse_number:-}" ]]; then
    issue_item_removed=1
  fi
  if ! draft_item=$(add_board_pr); then
    board_swap_failed="add"
    return 1
  fi
  if ! write_board_status "In progress" "$draft_item"; then
    board_swap_failed="status write"
    return 1
  fi
  # A failed response may still have removed an existing card.
  [[ -z "$board_item" ]] || issue_item_removed=1
  if [[ -n "$board_item" ]] && ! remove_board_item "$board_item"; then
    board_swap_failed="remove"
    return 1
  fi
}

restore_board_cards() {
  local restored_item=$board_item issue_node
  if (( issue_item_removed )); then
    issue_node=$(gh api "$issue_api" --jq 'select(.state == "open") | .node_id' 2>> "$d/report.log") &&
      [[ -n "$issue_node" ]] && restored_item=$(add_board_item "$issue_node") || return 1
  fi
  if [[ -n "$restored_item" ]]; then
    write_board_status Todo "$restored_item" || return 1
  fi
  [[ -z "$draft_item" ]] || remove_board_item "$draft_item"
}

close_draft() {
  (( draft_active )) || return 0
  local reason=$1
  if ! gh api -X PATCH "repos/$repository/pulls/$draft_number" -f state=closed >> "$d/report.log" 2>&1; then
    st "WARN failed to close draft PR; keeping the issue claim"
    release_claim=0
    return 1
  fi
  draft_active=0
  github pr-comment json "number=$draft_number" "body=$reason" -- \
    gh api -X POST "repos/$repository/issues/$draft_number/comments" -f body="$reason" \
    >> "$d/report.log" 2>&1 || st "WARN draft PR comment failed"
  restore_board_cards || st "WARN failed to restore the Project 5 issue card"
}

ready_draft() {
  local response is_draft
  # shellcheck disable=SC2016
  if response=$(gh api graphql -f id="$draft_node" -f query='
    mutation($id: ID!) {
      markPullRequestReadyForReview(input: {pullRequestId: $id}) {
        pullRequest { id isDraft }
      }
    }' 2>> "$pr_log") &&
    mutation_id markPullRequestReadyForReview pullRequest.id "$draft_node" <<< "$response" >/dev/null &&
    python3 -I -c 'import json, sys
pr = json.load(sys.stdin)["data"]["markPullRequestReadyForReview"]["pullRequest"]
sys.exit(pr["isDraft"] is not False)' <<< "$response"; then
    return 0
  fi
  # The mutation may have succeeded despite an incomplete response. Close
  # only when GitHub confirms the PR is still a draft.
  is_draft=$(gh api "repos/$repository/pulls/$draft_number" --jq '.draft' 2>> "$pr_log") || is_draft=
  case "$is_draft" in
    false) return 0 ;;
    true) return 1 ;;
    *) draft_active=0; release_claim=0; return 1 ;;
  esac
}

set_native_status() {
  local status=$1
  (( native_status_writable )) || return 1
  [[ "$status" != "Waiting Human" ]] || return 1
  local rc
  if [[ -n ${KOVAN_GITHUB_BROKER:-} ]]; then
    kgh issue-status json "number=$issue" "status=$status" >/dev/null 2>&1
    rc=$?
    case $rc in
      0) return 0 ;;
      43|44) native_status_writable=0 ;;
    esac
  elif gh api -X PATCH "$issue_api" -f "status=$status" >/dev/null 2>&1; then
    return 0
  fi
  printf 'WARN failed to set issue status to %s\n' "$status" >> "$d/report.log"
  return 1
}

set_issue_status() {
  local status=$1 board_rc=0
  if [[ -z "$board_item" ]]; then
    if (( ! ${board_lookup_failed:-0} )) && [[ -z ${KOVAN_GITHUB_BROKER:-} || ${KOVAN_PROJECT_GRAPHQL:-} == 1 ]]; then
      st "WARN no Project 5 item for $repository#$issue; board status not updated"
    fi
    set_native_status "$status"
    return
  fi
  if ! write_board_status "$status"; then
    printf 'WARN failed to set Project 5 status to %s\n' "$status" >> "$d/report.log"
    board_rc=1
  fi
  set_native_status "$status" || :
  return "$board_rc"
}

report() {
  local current reason='' board_row state item status
  github issue-comment json "number=$issue" "body=$1" -- \
    gh api -X POST "$issue_api/comments" -f body="$1" >> "$d/report.log" 2>&1 ||
    st "WARN outcome comment failed"
  if (( release_claim )); then
    if [[ -n "$restore_status" ]]; then
      if [[ -n "$board_item" ]]; then
        if board_row=$(read_board_status 2>> "$d/report.log") && [[ -n "$board_row" ]]; then
          IFS='|' read -r state item _ _ status _ <<< "$board_row"
          if [[ "$state" != OPEN ]]; then
            reason="issue is not open"
          elif [[ "$item" != "$board_item" || "$status" != "In progress" ]]; then
            reason="issue status is no longer In progress"
          fi
        else
          reason="issue state or status unavailable"
        fi
      elif ! current=$(github issue-get state "number=$issue" -- \
        gh api "$issue_api" --jq '[.state, (.status.name // "")] | join("/")' 2>/dev/null); then
        reason="issue state or status unavailable"
      elif [[ "$current" != open/* ]]; then
        reason="issue is not open"
      elif [[ "$current" != "open/In progress" ]]; then
        reason="issue status is no longer In progress"
      fi
      if [[ -n "$reason" ]]; then
        printf 'skip status restore: %s\n' "$reason" >> "$d/report.log"
      else
        set_issue_status "$restore_status" || :
      fi
    fi
    if (( owns_label )); then
      github label-remove json "number=$issue" label=in-progress -- \
        gh api -X DELETE "$issue_api/labels/in-progress" >> "$d/report.log" 2>&1 ||
        st "WARN label removal failed"
    fi
  fi
}

register_broker_job() {
  [[ -n ${KOVAN_GITHUB_BROKER:-} ]] || return 0
  broker_worker_launcher=${KOVAN_BROKER_WORKER_LAUNCHER:-}
  if [[ -n "$broker_worker_launcher" && "$broker_worker_launcher" != /* ]]; then
    printf 'KOVAN_BROKER_WORKER_LAUNCHER must be an absolute path.\n' >&2
    return 1
  fi
  broker_capability_file="$d/$temp_root/github-capability"
  (umask 077; kgh register capability "job=$batch/$id/$temp_root" "number=$issue" "branch=$br" > "$broker_capability_file")
}

revoke_broker_job() {
  [[ -n ${broker_capability_file:-} ]] || return 0
  if kgh revoke json "job=$batch/$id/$temp_root" >/dev/null 2>> "$claim_log"; then
    broker_capability_file=
  else
    st "WARN broker capability revocation failed"
  fi
}
