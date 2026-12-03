#!/usr/bin/env bash
# Usage: run-job.sh id issue author_tool author_model reviewer_tool reviewer_model [branch_suffix] [--repo owner/name] [--base branch]
# Outcome stages: claim, setup, author, commit, no_commit, push, pr.
set -uo pipefail
export AGY_CLI_AUTO_COMPACT_OVERRIDE=240K

requested_base=
if (( $# >= 8 )) && [[ ${@: -2:1} == --base && -n ${@: -1} ]]; then
  requested_base=${@: -1}
  set -- "${@:1:$#-2}"
fi
requested_repo=
if (( $# >= 8 )) && [[ ${@: -2:1} == --repo && -n ${@: -1} ]]; then
  requested_repo=${@: -1}
  set -- "${@:1:$#-2}"
fi
if (( $# < 6 || $# > 7 )) || [[ ${7:-} == --* ]]; then
  echo "Usage: $0 id issue author_tool author_model reviewer_tool reviewer_model [branch_suffix] [--repo owner/name] [--base branch]" >&2
  exit 2
fi

J=$(cd "${KOVAN_BATCH_DIR:-$(dirname -- "${BASH_SOURCE[0]}")}" && pwd -P) || exit 1
# Python helpers live next to this script, which is the checkout copy or the
# batch copy the dispatcher installed.
tool_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd) || exit 1
# shellcheck source=tools/kovan/repository.sh
source "$tool_dir/repository.sh" || exit 1
# shellcheck source=tools/kovan/accounting.sh
source "$tool_dir/accounting.sh" || exit 1

kgh() { "$tool_dir/kgh" "$repository" "$@"; }

github() {
  local broker_args=()
  while [[ $1 != -- ]]; do
    broker_args+=("$1")
    shift
  done
  shift
  if [[ -n ${KOVAN_GITHUB_BROKER:-} ]]; then
    kgh "${broker_args[@]}"
  else
    "$@"
  fi
}
batch=${J##*/}
batch_date=${KOVAN_BATCH_DATE:-${batch#day-}}
id=$1 issue=$2 at=$3 am=$4 rt=$5 rm=$6
[[ $id =~ ^[a-z0-9][a-z0-9-]{0,30}$ && $id != nogh ]] || { printf 'Invalid job id: %s\n' "$id" >&2; exit 2; }
branch_suffix=${7:-}
d=$J/$id
br=day/$issue-$batch_date${branch_suffix:+-$branch_suffix}
wt=$d/wt
log=$d/log.txt
repository=$kovan_default_repo
started_at=$(date -u +%FT%TZ)
release_claim=0
owns_label=0
restore_status=
project_status=1

pgit() { git -c core.hooksPath=/dev/null -c core.fsmonitor=false "$@"; }

# Read checkout objects using only the scratch config and the saved helpers.
push_head() (
  if [[ -n ${KOVAN_GITHUB_BROKER:-} ]]; then
    kgh push json "branch=$br" "worktree=$wt" "commit=$1"
    return
  fi
  local scratch
  cd -P -- "$TMPDIR" && [[ "$PWD" == "$TMPDIR" ]] || return 1
  scratch=$(mktemp -d push.XXXXXXXX) || return
  trap 'rm -rf -- "$scratch"' EXIT
  unset GIT_DIR GIT_COMMON_DIR GIT_WORK_TREE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
  export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0 GIT_NO_REPLACE_OBJECTS=1
  pgit -C "$scratch" init -q --bare --template= --object-format="$object_format" || return
  export GIT_ALTERNATE_OBJECT_DIRECTORIES="$objects"
  pgit -C "$scratch" update-ref --no-deref HEAD "$1" &&
    pgit "${push_credential_args[@]}" -c protocol.ext.allow=never -C "$scratch" push -q --no-verify --recurse-submodules=no -- "$push_url" "$push_refspec"
)

st() {
  echo "${event_time:-$(date -u +%FT%TZ)} $id #$issue $*" | tee -a "$d/status" >> "$J/events.log"
}

set_issue_status() {
  local status=$1
  (( project_status )) || return 1
  local rc
  if [[ -n ${KOVAN_GITHUB_BROKER:-} ]]; then
    kgh issue-status json "number=$issue" "status=$status" >/dev/null 2>&1
    rc=$?
    case $rc in
      0) return 0 ;;
      43|44) project_status=0 ;;
    esac
  elif gh api -X PATCH "$issue_api" -f "status=$status" >/dev/null 2>&1; then
    return 0
  fi
  printf 'WARN failed to set issue status to %s\n' "$status" >> "$d/report.log"
  return 1
}

report() {
  local current reason=
  github issue-comment json "number=$issue" "body=$1" -- \
    gh api -X POST "$issue_api/comments" -f body="$1" >> "$d/report.log" 2>&1 ||
    st "WARN outcome comment failed"
  if (( release_claim )); then
    if [[ -n "$restore_status" ]]; then
      if ! current=$(github issue-get state "number=$issue" -- \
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

fail() {
  local stage=$1 rc=$2
  st "FAIL $stage rc=$rc"
  record failed "$stage" || st "WARN outcome record failed"
  report "$(printf 'Job %s failed at %s (exit %s). Runner: %s. Model: %s. The log stays in the batch directory and is not posted here.' \
    "$id" "$stage" "$rc" "$at" "$am")"
  exit "$rc"
}

fill() {
  sed -e "s#{{ISSUE}}#$issue#g" -e "s#{{DIR}}#$d#g" -e "s#{{BRANCH}}#$br#g" "$J/$1" > "$d/$1"
}

setup() (
  local repo=$checkout ref=refs/heads/$br registered rc branch_head base_commit
  local keep_claim=0 n cand cand_ref
  flock 9 || return
  registered=$(git -C "$repo" worktree list --porcelain) || return
  if [[ -e "$wt" || -L "$wt" ]] || grep -Fxq -- "worktree $wt" <<< "$registered"; then
    echo "The job id is already in use. Retry with a new job id and a branch suffix (7th argument)." >&2
    echo collision
    return 1
  fi
  # Once a branch is found, keep the claim on any subsequent setup failure.
  trap 'if (( $? != 0 && keep_claim )); then echo collision; fi' EXIT
  for n in '' 2 3 4 5 6 7 8 9; do
    cand=$br${n:+-s$n}
    [[ "$cand" != "$requested_base" ]] || continue
    cand_ref=refs/heads/$cand
    if git -C "$repo" show-ref --verify --quiet "$cand_ref"; then
      rc=0
    else
      rc=$?
      (( rc == 1 )) || return "$rc"
      timeout 20 git -C "$repo" ls-remote --exit-code origin "$cand_ref" >/dev/null
      rc=$?
    fi
    case $rc in
      0)
        keep_claim=1
        [[ -z "$branch_suffix" ]] || break
        ;;
      2)
        br=$cand
        ref=$cand_ref
        break
        ;;
      *)
        if (( rc == 124 )); then
          keep_claim=1
          echo "Timed out checking $cand_ref on origin." >&2
        fi
        return "$rc"
        ;;
    esac
  done
  if (( rc == 0 )); then
    echo "The branch is already in use. Retry with a new job id and a branch suffix (7th argument)." >&2
    return 1
  fi

  if [[ -z "$requested_base" ]]; then
    git -C "$repo" fetch -q origin "refs/heads/$base_branch" || return
  fi
  git -C "$repo" branch --no-track "$br" "${base_sha:-refs/remotes/origin/$base_branch}" || return
  git -C "$repo" worktree add -q "$wt" "$br" >&2 &&
    fill author.md && fill review.md && base_commit=$(git -C "$wt" rev-parse HEAD) &&
    printf '%s\n%s\n' "$base_commit" "$br" && return 0
  rc=$?

  # A failed add can leave a registration. Only remove the one for our branch.
  if git -C "$repo" worktree list --porcelain |
    awk -v "path=worktree $wt" -v "branch=branch $ref" '
      /^worktree / { matching = ($0 == path) }
      matching && $0 == branch { found = 1 }
      END { exit !found }
    '; then
    git -C "$repo" worktree remove --force "$wt" || return "$rc"
  fi
  if branch_head=$(git -C "$repo" rev-parse --verify "$ref") &&
    git -C "$repo" merge-base --is-ancestor "$branch_head" "${base_sha:-refs/remotes/origin/$base_branch}"; then
    git -C "$repo" update-ref -d "$ref" "$branch_head"
  fi
  return "$rc"
) 9>"$J/.git.lock"

temp_root=
runner_pid=

cleanup() {
  if [[ -n "$runner_pid" ]]; then
    kill -KILL -- "-$runner_pid" 2>/dev/null || kill -KILL "$runner_pid" 2>/dev/null || true
    wait "$runner_pid" 2>/dev/null || true
  fi
  # Anchor deletion to the original physical job path.
  if [[ "$temp_root" == tmp.???????? ]]; then
    (cd -P -- "$d" && [[ "$PWD" == "$d" ]] && rm -rf --one-file-system -- "$temp_root") ||
      printf 'Could not remove job temporary directory: %s/%s\n' "$d" "$temp_root" >&2
  fi
}

start_worker() {
  (
    cd "$wt" || exit
    # The runner expands positional parameters inside the child shell.
    # shellcheck disable=SC2016
    exec env -u GH_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN \
      -u SSH_AUTH_SOCK -u GIT_CONFIG_PARAMETERS -u GIT_ASKPASS -u SSH_ASKPASS -u DOCKER_AUTH_CONFIG \
      GH_CONFIG_DIR="$J/nogh" GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND=false \
      GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=credential.helper GIT_CONFIG_VALUE_0= \
      setsid timeout --kill-after=30s 100m bash -c '
        p=$(cat "$2") || exit
        case "$0" in
          codex)    codex exec -m "$1" --dangerously-bypass-approvals-and-sandbox -C "$PWD" --add-dir "$4" -o "$3" "$p" ;;
          agy)      agy -p "$p" --model "$1" --dangerously-skip-permissions --add-dir "$4" > "$3" ;;
          opencode) opencode run --auto -m "$1" "$p" > "$3" ;;
          *)        printf "Unknown runner: %s\n" "$0" >&2; exit 2 ;;
        esac' "$at" "$am" "$d/author.md" "$d/author.out" "$d"
  ) </dev/null >> "$log" 2>&1 &
  runner_pid=$!
}

mkdir -p "$d" "$J/nogh" || exit 1
refuse_setup() {
  st "FAIL setup rc=1 $1"
  record failed setup || st "WARN outcome record failed"
  exit 1
}

on_signal() {
  local rc=$((128 + $1))
  trap '' HUP INT TERM
  cancel_accounting
  cleanup
  runner_pid= temp_root=
  if [[ -n ${worker_started_at:-} && -z ${outcome_recorded:-} ]]; then
    worker_finished_at=${worker_finished_at:-$(date -u +%FT%T.%NZ)}
    event_time=$worker_finished_at st "end rc=$rc"
    local outcome=failed
    [[ -z ${url:-} ]] || outcome=interrupted
    record "$outcome" signal "${url:-}" "${url:+$after}" || st "WARN outcome record failed"
  fi
  exit "$rc"
}

trap cleanup EXIT
trap 'on_signal 1' HUP
trap 'on_signal 2' INT
trap 'on_signal 15' TERM
temp_root=$(cd -P -- "$d" && [[ "$PWD" == "$d" ]] && mktemp -d tmp.XXXXXXXX) || refuse_setup 'could not create temporary directory'
export TMPDIR="$d/$temp_root" TMP="$d/$temp_root" TEMP="$d/$temp_root"

if [[ -n "$requested_repo" && ! -e "$d/repo" && ! -L "$d/repo" ]]; then
  repository=$requested_repo
  kovan_select_repo "$repository" || refuse_setup 'repository is not allow-listed'
  (set -o noclobber; printf '%s\n' "$repository" > "$d/repo") ||
    refuse_setup 'could not write repository'
else
  repository=$(kovan_read_job_repo "$d") || refuse_setup 'could not read repository'
  [[ -z "$requested_repo" || "$requested_repo" == "$repository" ]] ||
    refuse_setup 'requested repository differs from saved repository'
  kovan_select_repo "$repository" || refuse_setup 'repository is not allow-listed'
fi
# A job without a written goal must not claim an issue or start a worker.
if [[ ! -s "$d/scope.md" ]]; then
  printf 'Missing or empty scope: %s\n' "$d/scope.md" >&2
  st "FAIL setup rc=1 missing or empty scope"
  record failed setup || st "WARN outcome record failed"
  exit 1
fi
setup_log=$d/setup.log
: > "$setup_log"
if ! kovan_check_push_url -C "$checkout" 2>> "$setup_log"; then
  printf 'Expected exactly one push URL matching the selected repository.\n' >> "$setup_log"
  refuse_setup 'checkout missing or push URL mismatch'
fi
if ! kovan_check_fetch_url -C "$checkout" 2>> "$setup_log"; then
  printf 'Expected exactly one origin fetch URL matching the selected repository. Fix it with: git -C %s config --replace-all remote.origin.url %s\n' "$checkout" "$repo_url" >> "$setup_log"
  refuse_setup 'origin fetch URL mismatch'
fi
kovan_read_base || refuse_setup 'checkout default branch unavailable at origin/HEAD'
default_branch=$base_branch
base_sha=
if [[ "$requested_base" == "$base_branch" ]]; then
  requested_base=
fi
if [[ -n "$requested_base" ]]; then
  [[ -z ${KOVAN_GITHUB_BROKER:-} ]] || refuse_setup 'stacked base not supported in broker mode'
  [[ "$requested_base" != "$br" ]] || refuse_setup 'base branch is the job branch'
  # origin/HEAD is a symbolic ref, so it cannot store a fetched parent.
  if [[ "$requested_base" == HEAD || "$requested_base" == -* ]] ||
    ! pgit -C "$checkout" check-ref-format "refs/heads/$requested_base"; then
    refuse_setup 'invalid base branch name'
  fi
  timeout 20 git -C "$checkout" fetch -q --no-tags origin \
    "+refs/heads/$requested_base:refs/remotes/origin/$requested_base" 2>> "$setup_log" ||
    refuse_setup "base branch $requested_base is missing from origin or could not be fetched"
  kovan_verify_parent_pr
  base_branch=$requested_base
fi
issue_api=repos/$repository/issues/$issue
github issue-get issue "number=$issue" -- \
  gh api "$issue_api" --jq '"# #\(.number) \(.title)\n\n\(.body)"' > "$d/issue.md" 2>&1
github issue-comments comments "number=$issue" -- \
  gh api --paginate "$issue_api/comments?per_page=100" --jq '.[] | "\n---\n\(.user.login) \(.created_at):\n\(.body)"' >> "$d/issue.md" 2>&1
claim_log=$d/claim.log
if ! status=$(github issue-get status "number=$issue" -- \
  gh api "$issue_api" --jq '.status.name // empty' 2> "$claim_log"); then
  if [[ "$repository" != "$kovan_default_repo" ]] &&
    grep -Eixq '(gh: )?issue (is )?not on the project( \(HTTP 404\))?\.?' "$claim_log"; then
    status=
  else
    st "SKIP issue status unavailable"
    record no_change claim || st "WARN outcome record failed"
    exit 0
  fi
fi
if [[ "$repository" != "$kovan_default_repo" && -z "$status" ]]; then
  project_status=0
fi
if [[ "$status" == "In review" ]]; then
  st "SKIP issue in review (reset the status to Todo if its PR was closed unmerged)"
  record no_change claim || st "WARN outcome record failed"
  exit 0
fi
claim=$(github issue-get claim "number=$issue" -- \
  gh api "$issue_api" --jq '[.labels[].name]|index("in-progress")' 2>> "$claim_log") ||
  fail claim "$?" "$claim_log"
has_label=0
if [[ -n "$claim" && "$claim" != null ]]; then
  has_label=1
fi
if [[ "$status" == "In progress" ]] || (( has_label )); then
  last_claim=$(github issue-comments claim-comments "number=$issue" -- \
    gh api --paginate "$issue_api/comments?per_page=100" \
    --jq '.[] | select(.body | startswith("Claimed: Tezgah batch")) | .body | split("\n")[0]' \
    2>> "$claim_log" | tail -n 1) || fail claim "$?" "$claim_log"
  if [[ "$last_claim" != "Claimed: Tezgah batch $batch job "* ]]; then
    st "SKIP claimed by someone else"
    record no_change claim || st "WARN outcome record failed"
    exit 0
  fi
  release_claim=1
  owns_label=$has_label
  if [[ "$status" == "In progress" ]]; then
    restore_status=Todo
  elif set_issue_status "In progress"; then
    restore_status=${status:-Todo}
  fi
else
  if set_issue_status "In progress"; then
    restore_status=${status:-Todo}
  else
    github label-add json "number=$issue" labels=in-progress -- \
      gh api -X POST "$issue_api/labels" -f 'labels[]=in-progress' > "$claim_log" 2>&1 ||
      fail claim "$?" "$claim_log"
    owns_label=1
  fi
  release_claim=1
  github issue-comment json "number=$issue" "body=Claimed: Tezgah batch $batch job $id, branch $br." -- \
    gh api -X POST "$issue_api/comments" -f body="Claimed: Tezgah batch $batch job $id, branch $br." \
    > "$claim_log" 2>&1 || fail claim "$?" "$claim_log"
fi

if [[ -n ${KOVAN_GITHUB_BROKER:-} ]]; then
  printf '%s\n' 'open-PR lookup: body references are not checked in broker mode' > "$d/open-prs.log"
  if ! {
    github pulls-open json -- | python3 -I -c '
import json
import sys

issue = sys.argv[1]
prefixes = (f"day/{issue}-", f"night/{issue}-")
print(json.dumps([
    dict(number=pr["number"], title=pr["title"], headRefName=pr["ref"], isDraft=pr["draft"])
    for pr in json.load(sys.stdin) if pr["ref"].startswith(prefixes)
]))
' "$issue"
  } > "$d/open-prs.json" 2>> "$d/open-prs.log"; then
    printf '%s\n' 'open-PR lookup failed; see open-prs.log' >> "$log"
    printf '[]\n' > "$d/open-prs.json"
  fi
elif ! python3 -I - "$repository" "$issue" > "$d/open-prs.json" 2> "$d/open-prs.log" <<'PY'
import json
import re
import subprocess
import sys

repository, issue = sys.argv[1:]
branch_prefixes = (f"day/{issue}-", f"night/{issue}-")
reference = re.compile(rf"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?|refs):?\s+#{re.escape(issue)}\b", re.I)
matches = []
page = 1
while True:
    pulls = json.loads(subprocess.check_output([
        "gh", "api", f"repos/{repository}/pulls?state=open&per_page=100&page={page}",
    ]))
    for pr in pulls:
        head = (pr.get("head") or {}).get("ref", "")
        if head.startswith(branch_prefixes) or reference.search(pr["body"] or ""):
            matches.append(dict(number=pr["number"], title=pr["title"], headRefName=head,
                                isDraft=pr.get("draft", False)))
    if len(pulls) < 100:
        break
    page += 1
print(json.dumps(matches))
PY
then
  printf '%s\n' 'open-PR lookup failed; see open-prs.log' >> "$log"
  printf '[]\n' > "$d/open-prs.json"
fi
setup_out=$(setup 2> "$setup_log") || {
  rc=$?
  # Keep the issue claimed when a job or branch already exists.
  if [[ "$setup_out" == collision ]]; then
    release_claim=0
  fi
  fail setup "$rc" "$setup_log"
}
{
  IFS= read -r base
  IFS= read -r chosen_br
} <<< "$setup_out"
release_after_setup=$release_claim
if [[ "$chosen_br" != "$br" ]]; then
  release_claim=0
  br=$chosen_br
  st "branch $br (auto suffix)"
  github issue-comment json "number=$issue" "body=Branch for job $id is $br (auto suffix)." -- \
    gh api -X POST "$issue_api/comments" -f body="Branch for job $id is $br (auto suffix)." \
    >> "$setup_log" 2>&1 || fail setup "$?" "$setup_log"
fi

if ! kovan_check_push_url -C "$checkout" 2>> "$setup_log"; then
  printf 'Expected exactly one push URL matching KOVAN_PUSH_URL or its default.\n' >> "$setup_log"
  fail setup 1 "$setup_log"
fi
# GIT_CONFIG_GLOBAL=/dev/null and GIT_CONFIG_NOSYSTEM=1 in push_head hide
# generic helpers from every scope, so refuse them instead of losing
# credentials at push time.
generic_helpers=()
mapfile -d '' -t generic_helpers < <(pgit config --global --includes --null --get-all credential.helper 2>/dev/null)
wait "$!" || [[ $? == 1 ]] || fail setup "$?" "$setup_log"
system_generic_helpers=()
mapfile -d '' -t system_generic_helpers < <(pgit config --system --includes --null --get-all credential.helper 2>/dev/null)
wait "$!" || [[ $? == 1 ]] || fail setup "$?" "$setup_log"
local_generic_helpers=()
# Read from the job worktree so an includeIf "onbranch:..." include is
# evaluated against the branch that will be pushed.
mapfile -d '' -t local_generic_helpers < <(pgit -C "$wt" config --local --includes --null --get-all credential.helper 2>/dev/null)
wait "$!" || [[ $? == 1 ]] || fail setup "$?" "$setup_log"
# --worktree is fatal in a multi-worktree repository unless the extension is
# enabled, and git ignores config.worktree without it.
worktree_config=$(pgit -C "$wt" config --type=bool --get extensions.worktreeConfig 2>> "$setup_log")
rc=$?
if (( rc != 0 && rc != 1 )); then
  fail setup "$rc" "$setup_log"
fi
worktree_generic_helpers=()
if [[ "$worktree_config" == true ]]; then
  mapfile -d '' -t worktree_generic_helpers < <(pgit -C "$wt" config --worktree --includes --null --get-all credential.helper 2>/dev/null)
  wait "$!" || [[ $? == 1 ]] || fail setup "$?" "$setup_log"
fi
for generic_helper in "${generic_helpers[@]}" "${system_generic_helpers[@]}" "${local_generic_helpers[@]}" "${worktree_generic_helpers[@]}"; do
  if [[ -n "$generic_helper" ]]; then
    printf 'A generic global credential.helper is not supported; scope the helper to the push URL (credential.<scheme>://<host>.helper).\n' >> "$setup_log"
    fail setup 1 "$setup_log"
  fi
done
push_credential_args=()
if [[ "$push_url" =~ ^(https?://)([^/?\#]+) ]]; then
  helper_key="credential.${BASH_REMATCH[1]}${BASH_REMATCH[2]##*@}.helper"
  # Git returns 1 when the key has no values. NUL delimiters preserve helper commands.
  mapfile -d '' -t push_helpers < <(pgit config --global --null --get-all "$helper_key" 2>/dev/null)
  wait "$!" || [[ $? == 1 ]] || fail setup "$?" "$setup_log"
  # Replay every snapshot entry in order; an empty value resets the helper list.
  push_credential_args=(-c "$helper_key=")
  for helper in "${push_helpers[@]}"; do
    push_credential_args+=(-c "$helper_key=$helper")
  done
fi

push_refspec="HEAD:refs/heads/$br"
objects=$(pgit -C "$wt" rev-parse --path-format=absolute --git-path objects 2>> "$setup_log") || fail setup "$?" "$setup_log"
object_format=$(pgit -C "$wt" rev-parse --show-object-format 2>> "$setup_log") || fail setup "$?" "$setup_log"

release_claim=$release_after_setup
worker_started_at=$(date -u +%FT%T.%NZ)
start_class=
if [[ ${KOVAN_TASK_CLASS:-} =~ ^[a-z0-9-]+$ ]]; then
  start_class=" class=$KOVAN_TASK_CLASS"
fi
event_time=$worker_started_at st "start author=$at:$am reviewer=$rt:$rm$start_class"

start_worker
rc=0
wait "$runner_pid" || rc=$?
kill -KILL -- "-$runner_pid" 2>/dev/null || true
runner_pid=
worker_finished_at=$(date -u +%FT%T.%NZ)
event_time=$worker_finished_at st "author rc=$rc"
(( rc == 0 )) || fail author "$rc" "$log"

after_branch=$(pgit -C "$wt" symbolic-ref --quiet HEAD 2>> "$log") || fail commit "$?" "$log"
if [[ "$after_branch" != "refs/heads/$br" ]]; then
  printf 'Worker left the job branch.\n' >> "$log"
  fail commit 1 "$log"
fi
changes=$(pgit -C "$wt" status --porcelain 2>> "$log") || fail commit "$?" "$log"
if [ -n "$changes" ]; then
  {
    pgit -C "$wt" add -A && pgit -C "$wt" commit -qm "chore: commit remaining worker changes"
  } >> "$log" 2>&1 || fail commit "$?" "$log"
fi
after=$(pgit -C "$wt" rev-parse --verify HEAD 2>> "$log") || fail commit "$?" "$log"
n=$(pgit -C "$wt" rev-list --count "$base..$after" 2>> "$log") || fail commit "$?" "$log"
if [ "$n" = 0 ]; then
  [ -f "$d/summary.md" ] || fail no_commit 1 "$log"
  st "DONE no-commits"
  record no_change no_commit || st "WARN outcome record failed"
  report "Tezgah job \`$id\` ($at) ended without a commit. The worker summary stays in the batch directory (\`$id/summary.md\`) and is not posted here."
  exit 0
fi

push_log=$d/push.log
push_head "$after" > "$push_log" 2>&1 || fail push "$?" "$push_log"
pr_log=$d/pr.log
title=$(pgit -C "$wt" log --reverse --format=%s "$base..$after" 2> "$pr_log") || fail pr "$?" "$pr_log"
title=${title%%$'\n'*}
issue_suffix='[[:space:]]*\(#[0-9]+\)[[:space:]]*$'
if [[ "$title" =~ $issue_suffix ]]; then
  title=${title%"${BASH_REMATCH[0]}"}
fi
{
  if [ -f "$d/summary.md" ]; then
    head -c 5000 "$d/summary.md"
  fi
} > "$d/pr-body.md" 2>> "$pr_log" || fail pr "$?" "$pr_log"
keyword=Refs issue_keywords='refs|closes|fixes|resolves'
[[ -z "$requested_base" ]] || { keyword=Closes issue_keywords='closes|fixes|resolves'; }
if ! grep -Eiq "^($issue_keywords) #${issue}[[:space:]]*$" "$d/pr-body.md"; then
  printf '\n\n%s #%s\n' "$keyword" "$issue" >> "$d/pr-body.md" 2>> "$pr_log" || fail pr "$?" "$pr_log"
fi
if [[ -n "$requested_base" ]]; then
  printf '\n\nStacked on %s. Retarget to %s after the parent merges; the issue closes when this PR reaches %s.\n' \
    "$base_branch" "$default_branch" "$default_branch" >> "$d/pr-body.md" 2>> "$pr_log" || fail pr "$?" "$pr_log"
fi
risk_floor_script=
if [[ -f "$tool_dir/pr_risk_floor.py" ]]; then
  risk_floor_script=$tool_dir/pr_risk_floor.py
elif [[ -f "$tool_dir/../../scripts/ci/pr_risk_floor.py" ]]; then
  risk_floor_script=$tool_dir/../../scripts/ci/pr_risk_floor.py
fi
risk_floor=
risk_owner_merge=
if [[ -n "$risk_floor_script" ]]; then
  risk_diff_base=${requested_base:+$base}
  if risk_out=$(pgit -C "$wt" diff -z --no-renames --name-only "${risk_diff_base:-refs/remotes/origin/$base_branch}...HEAD" 2>> "$d/report.log" |
    python3 "$risk_floor_script" --null 2>> "$d/report.log"); then
    while IFS= read -r line; do
      case "$line" in
        risk:low|risk:medium|risk:high|risk:critical)
          risk_floor=$line
          ;;
        owner-merge)
          risk_owner_merge=owner-merge
          ;;
      esac
    done <<< "$risk_out"
  else
    st "WARN risk floor calculation failed"
  fi
else
  st "WARN pr_risk_floor.py not found"
fi
if [[ -n "$risk_owner_merge" ]]; then
  printf '\n\nRisk floor: %s (owner-merge: rule file touched; Owner merge required).\n' \
    "$risk_floor" >> "$d/pr-body.md" 2>> "$pr_log" || fail pr "$?" "$pr_log"
fi
url=$(github pr-create url "base=$base_branch" "head=$br" "title=$title" "body-file=$d/pr-body.md" -- \
  gh pr create -R "$repository" --base "$base_branch" --head "$br" --title "$title" --body-file "$d/pr-body.md" 2>> "$pr_log") ||
  fail pr "$?" "$pr_log"
[ -n "$url" ] || fail pr 1 "$pr_log"
# Copy the tracked issue's area labels and apply low, medium, or high risk floors.
# Critical floors require orchestrator classification. Labeling failures only warn.
pr_number=${url##*/}
if [[ ! "$pr_number" =~ ^[0-9]+$ ]]; then
  st "WARN area label copy failed"
else
  area_args=()
  area_labels=$(github issue-get areas "number=$issue" -- \
    gh api "$issue_api" \
    --jq '[.labels[].name | select(startswith("area:"))] | .[]' 2>> "$d/report.log")
  area_rc=$?
  if (( area_rc != 0 )); then
    st "WARN area label copy failed"
  else
    dropped=0
    while IFS= read -r label; do
      [[ -z "$label" ]] && continue
      if [[ "$label" =~ ^area:[a-z0-9][a-z0-9-]*$ ]]; then
        if [[ -n ${KOVAN_GITHUB_BROKER:-} ]]; then
          area_args+=("labels=$label")
        else
          area_args+=(-f "labels[]=$label")
        fi
      else
        st "WARN dropped area label with unsupported characters: $label"
        dropped=$((dropped + 1))
      fi
    done <<< "$area_labels"
    if (( ${#area_args[@]} == 0 )) && (( dropped > 0 )); then
      st "WARN no valid area label to copy"
    elif (( ${#area_args[@]} == 0 )); then
      st "WARN issue has no area label"
    fi
  fi
  pr_label_args=("${area_args[@]}")
  if [[ -n "$risk_floor" && "$risk_floor" != risk:critical ]]; then
    if [[ -n ${KOVAN_GITHUB_BROKER:-} ]]; then
      pr_label_args+=("labels=$risk_floor")
    else
      pr_label_args+=(-f "labels[]=$risk_floor")
    fi
  fi
  if (( ${#pr_label_args[@]} > 0 )) && ! github pr-labels-add json "number=$pr_number" "${pr_label_args[@]}" -- \
    gh api -X POST "repos/$repository/issues/$pr_number/labels" "${pr_label_args[@]}" \
    >> "$d/report.log" 2>&1; then
    if (( ${#area_args[@]} > 0 )); then
      st "WARN area label copy failed"
    else
      st "WARN risk label add failed"
    fi
  fi
  if [[ "$risk_floor" == "risk:critical" ]]; then
    floor_comment="Risk floor: risk:critical (${risk_owner_merge:+owner-merge; }no risk label applied; orchestrator must review and apply risk:critical)."
    github pr-comment json "number=$pr_number" "body=$floor_comment" -- \
      gh api -X POST "repos/$repository/issues/$pr_number/comments" -f "body=$floor_comment" \
      >> "$d/report.log" 2>&1 || st "WARN risk floor comment failed"
  fi
fi
if set_issue_status "In review"; then
  # The status now marks the open PR, so the legacy claim label is redundant.
  # Without that status the label is the only claim marker and must stay.
  if (( owns_label )); then
    github label-remove json "number=$issue" label=in-progress -- \
      gh api -X DELETE "$issue_api/labels/in-progress" >> "$d/report.log" 2>&1 ||
      st "WARN label removal failed"
  fi
fi
st "DONE pr=$url Review: Titiz on the PR."
record pr pr "$url" "$after" || st "WARN outcome record failed"
exit 0
