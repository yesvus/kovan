#!/usr/bin/env bash
# Usage: run-fix.sh <id> <name> <runner> <model> [--repo owner/name]
set -euo pipefail
export AGY_CLI_AUTO_COMPACT_OVERRIDE=240K

requested_repo=
if (( $# == 6 )) && [[ $5 == --repo && -n $6 ]]; then
  requested_repo=$6
  set -- "$1" "$2" "$3" "$4"
fi
if (( $# != 4 )); then
  printf 'Usage: %s <id> <name> <runner> <model> [--repo owner/name]\n' "$0" >&2
  exit 2
fi

id=$1 name=$2 runner=$3 model=$4
name_re='^[a-z0-9][a-z0-9-]{0,30}$'
[[ "$id" =~ $name_re ]] || { printf 'Invalid job id: %s\n' "$id" >&2; exit 2; }
[[ "$name" =~ $name_re ]] || { printf 'Invalid fix name: %s\n' "$name" >&2; exit 2; }
case "$runner" in
  codex|agy|opencode) ;;
  *) printf 'Unknown runner: %s\n' "$runner" >&2; exit 2 ;;
esac
if [[ -z "$model" || "$model" =~ [[:space:]] || "$model" == -* ]]; then
  printf 'Invalid model: %s\n' "$model" >&2
  exit 2
fi
fix_timeout=${KOVAN_FIX_TIMEOUT:-30m}
worker_kill_after=30s
# timeout(1) treats 0 as "no limit", which would hold the job lock forever.
if [[ ! "$fix_timeout" =~ ^0*[1-9][0-9]*[smhd]?$ ]]; then
  printf 'Invalid KOVAN_FIX_TIMEOUT: %s\n' "$fix_timeout" >&2
  exit 2
fi
kill_after=${KOVAN_FIX_KILL_AFTER:-30}
if [[ ! "$kill_after" =~ ^[0-9]+$ ]]; then
  printf 'Invalid KOVAN_FIX_KILL_AFTER: %s\n' "$kill_after" >&2
  exit 2
fi

export GIT_TERMINAL_PROMPT=0
# Parent-side git never runs hooks: the worker can write them.
pgit() { git -c core.hooksPath=/dev/null -c core.fsmonitor=false "$@"; }

# Read checkout objects using only the scratch config and the saved helpers.
push_head() (
  if [[ -n ${KOVAN_GITHUB_BROKER:-} ]]; then
    kgh push json "branch=$branch" "worktree=$wt" "commit=$1"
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

J=$(cd "${KOVAN_BATCH_DIR:-$(dirname -- "${BASH_SOURCE[0]}")}" && pwd -P) || exit 1
tool_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd) || exit 1
# shellcheck source=tools/kovan/repository.sh
source "$tool_dir/repository.sh"
[[ -f $tool_dir/board.sh && -r $tool_dir/board.sh ]] || { printf 'Board helper unavailable: %s\n' "$tool_dir/board.sh" >&2; exit 1; }
# shellcheck source=tools/kovan/accounting.sh
source "$tool_dir/accounting.sh"

kgh() {
  local limit=60
  [[ $1 == push ]] && limit=300
  timeout "$limit" "$tool_dir/kgh" "$repository" "$@"
}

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
d=$J/$id
wt=$d/wt
spec=$d/$name.md
raw_out=$d/$name.out
summary=$d/$name.summary
log=$d/$name.log
push_log=$d/$name.push.log
lock_file=$d/.fix.lock
pid_file=$d/$name.pid

runner_pid=
repository=
fix_notified=0
temp_root=
owns_pid_file=0
worker_active=0

notify_fix_outcome() {
  [[ -n ${KOVAN_INBOX_PR:-} && -x "$tool_dir/notify-inbox.sh" ]] || return 0
  [[ $fix_notified == 0 ]] || return 0
  fix_notified=1
  local repo=$repository
  if [[ -z "$repo" ]]; then
    repo=$(kovan_read_job_repo "$d") || repo=$kovan_default_repo
  fi
  local issue=none pr= url stamp job issue_token event detail
  # Fix events inherit the issue and PR from the parent job's status.
  if [[ -f "$d/status" && ! -L "$d/status" ]]; then
    while read -r stamp job issue_token event detail; do
      if [[ "$job" == "$id" && "$issue_token" =~ ^#[0-9]+$ ]]; then
        issue=${issue_token#\#}
        if [[ "$event" == DONE && "$detail" == pr=* ]]; then
          url=${detail%% *}
          url=${url#pr=}
          if [[ "${url##*/}" =~ ^[1-9][0-9]*$ &&
                "$url" == "https://github.com/$repo/pull/${url##*/}" ]]; then
            pr=$url
          fi
        fi
      fi
    done < "$d/status"
  fi
  "$tool_dir/notify-inbox.sh" "$id" "fix:$name" "$1" "$repo" "$issue" "$pr" "${2:-}" 9>&- || :
}

st() {
  local line
  line="${event_time:-$(date -u +%FT%TZ)} $id $name $*"
  printf '%s\n' "$line" >> "$J/events.log"
  [[ -d "$d" ]] && printf '%s\n' "$line" >> "$d/status"
  case "$1" in
    'pushed '*) notify_fix_outcome done "${1##* head=}" ;;
    no-commit) notify_fix_outcome no_commit ;;
    'FAIL '*) [[ -n ${accounting_signal:-} ]] || notify_fix_outcome failed ;;
  esac
  return 0
}

safe_excerpt() {
  local -a budget=()
  [[ -z ${accounting_signal:-} ]] || budget=(timeout --kill-after=1 1)
  "${budget[@]}" python3 - "$1" "$2" <<'PY'
import re
import sys
from pathlib import Path

path, kind = sys.argv[1:]
lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
sensitive = re.compile(
    r'token|secret|password|authorization|bearer|api[_-]?key|gh[pousr]_|github_pat_|_auth_config|"auths?"\s*:',
    re.I,
)
assignment = re.compile(r"^\s*(?:(?:export|declare -x)\s+)?[a-zA-Z_][a-zA-Z0-9_]*=")
env_dump = re.compile(r"^\s*(?:environment(?: variables| dump)?\s*:|(?:\+\s*)?(?:env|printenv|export -p)\s*$)", re.I)
safe = []
in_dump = False
for index, line in enumerate(lines):
    if env_dump.search(line):
        in_dump = True
    if in_dump:
        if not line.strip():
            in_dump = False
        continue
    if kind != "summary" and index < len(lines) - 20:
        continue
    if not sensitive.search(line) and not assignment.search(line):
        safe.append(line)
text = "\n".join(safe)[:4000]
if text:
    print(text)
PY
}

write_summary() {
  if [[ -s "$raw_out" ]]; then
    safe_excerpt "$raw_out" summary > "$summary" || : > "$summary"
  elif [[ -s "$log" ]]; then
    safe_excerpt "$log" log > "$summary" || : > "$summary"
  else
    : > "$summary"
  fi
}

report_no_commit() {
  local pr body
  # The worker summary is untrusted local material; it is never published.
  # Bounded: these run while the job lock is held.
  pr=$(github pulls-open pull-heads -- \
    timeout 60 gh api --paginate "repos/$repository/pulls?state=open&per_page=100" \
    --jq '.[] | [.number, (.head.repo.full_name // "-"), .head.ref, .head.sha] | @tsv' 2>> "$log" |
    awk -F '\t' -v repo="$repository" -v branch="$branch" -v sha="$before" '
      $2 == repo && $3 == branch && $4 == sha { number = $1; count++ }
      END { if (count == 1) print number }
    ') || pr=
  if [[ ! "$pr" =~ ^[1-9][0-9]*$ ]]; then
    st "WARN no-commit report skipped: no unique open PR for the synced head"
    return 0
  fi
  body="Tezgah fix \`$id/$name\` ($runner) ended without a commit. The worker summary stays in the batch directory (\`$id/$name\` summary file) and is not posted here."
  github pr-comment json "number=$pr" "body=$body" -- \
    timeout 60 gh api -X POST "repos/$repository/issues/$pr/comments" -f body="$body" >> "$log" 2>&1 ||
    st "WARN no-commit report failed"
  return 0
}

check_worktree() {
  local wt_real top top_real
  [[ -d "$wt" && -e "$wt/.git" ]] || return 1
  wt_real=$(cd "$wt" && pwd -P) || return 1
  top=$(pgit -C "$wt" rev-parse --show-toplevel 2>/dev/null) || return 1
  top_real=$(cd "$top" && pwd -P) || return 1
  [[ "$top_real" == "$wt_real" ]]
}

save_dirty_patch() (
  local scratch index
  cd -P -- "$TMPDIR" && [[ "$PWD" == "$TMPDIR" ]] || return 1
  scratch=$(mktemp -d patch.XXXXXXXX) || return 1
  trap 'rm -rf -- "$scratch"' EXIT
  index=$(pgit -C "$wt" rev-parse --path-format=absolute --git-path index) || return 1
  # Mark untracked files for diffing without changing the worker's staging.
  cp -- "$index" "$scratch/index" || return 1
  export GIT_INDEX_FILE="$PWD/$scratch/index"
  pgit -C "$wt" add -N -- . &&
    pgit -C "$wt" diff --binary --no-ext-diff --no-textconv --no-color HEAD -- > "$scratch/patch" &&
    mv -fT -- "$scratch/patch" "$d/$name.patch"
)

cleanup() {
  if [[ -n "$runner_pid" ]] &&
    { kill -0 -- "-$runner_pid" 2>/dev/null || kill -0 "$runner_pid" 2>/dev/null; }; then
    kill -TERM -- "-$runner_pid" 2>/dev/null || kill -TERM "$runner_pid" 2>/dev/null || true
    local waited=0
    while kill -0 -- "-$runner_pid" 2>/dev/null && (( waited < kill_after )); do
      sleep 1
      waited=$((waited + 1))
    done
    kill -KILL -- "-$runner_pid" 2>/dev/null || true
    kill -KILL "$runner_pid" 2>/dev/null || true
    wait "$runner_pid" 2>/dev/null || true
  fi
  runner_pid=
  if (( owns_pid_file )); then
    rm -f "$pid_file"
    owns_pid_file=0
  fi
}

remove_temp_root() {
  # Anchor deletion to the original physical job path.
  if [[ "$temp_root" == "$name".tmp.???????? ]]; then
    (cd -P -- "$d" && [[ "$PWD" == "$d" ]] && rm -rf --one-file-system -- "$temp_root") ||
      printf 'Could not remove fix temporary directory: %s/%s\n' "$d" "$temp_root" >&2
  fi
}

on_signal() {
  local sig=$1
  trap '' HUP INT TERM
  cancel_accounting
  (( kill_after <= 5 )) || kill_after=5
  cleanup
  if (( worker_active )); then
    worker_active=0
    worker_finished_at=${worker_finished_at:-$(date -u +%FT%T.%NZ)}
    if [[ -z ${worker_end_logged:-} ]]; then
      event_time=$worker_finished_at st "end rc=$((128 + sig))"
    fi
    if [[ -z ${round_recorded:-} ]]; then
      record_round "$((128 + sig))"
    fi
    write_summary
  fi
  st "FAIL signal sig=$sig"
  exit $((128 + sig))
}

trap 'cleanup; remove_temp_root' EXIT
trap 'on_signal 1' HUP
trap 'on_signal 2' INT
trap 'on_signal 15' TERM

if [[ ! -d "$d" ]]; then
  printf 'Missing or invalid worktree: %s\n' "$wt" >&2
  st "FAIL missing-worktree"
  exit 1
fi

temp_root=$(cd -P -- "$d" && [[ "$PWD" == "$d" ]] && mktemp -d "$name.tmp.XXXXXXXX") ||
  { st "FAIL temp-root"; exit 1; }
export TMPDIR="$d/$temp_root" TMP="$d/$temp_root" TEMP="$d/$temp_root"

if ! check_worktree; then
  printf 'Missing or invalid worktree: %s\n' "$wt" >&2
  st "FAIL missing-worktree"
  exit 1
fi
if [[ ! -f "$spec" || ! -r "$spec" ]]; then
  printf 'Missing or unreadable spec: %s\n' "$spec" >&2
  st "FAIL missing-spec"
  exit 1
fi

exec 9>"$lock_file"
if ! flock -n 9; then
  st "queued"
  flock 9 || { rc=$?; st "FAIL lock rc=$rc"; exit "$rc"; }
fi

if ! check_worktree; then
  printf 'Missing or invalid worktree: %s\n' "$wt" >&2
  st "FAIL missing-worktree"
  exit 1
fi
if [[ ! -f "$spec" || ! -r "$spec" ]]; then
  printf 'Missing or unreadable spec: %s\n' "$spec" >&2
  st "FAIL missing-spec"
  exit 1
fi
if ! branch=$(pgit -C "$wt" symbolic-ref --quiet --short HEAD 2>/dev/null) || [[ -z "$branch" ]]; then
  printf 'Worktree is not on a branch (detached HEAD): %s\n' "$wt" >&2
  st "FAIL detached-head"
  exit 1
fi
if ! status_out=$(pgit -C "$wt" status --porcelain --untracked-files=normal 2>/dev/null); then
  printf 'Failed to inspect worktree status: %s\n' "$wt" >&2
  st "FAIL git-status"
  exit 1
fi
if [[ -n "$status_out" ]]; then
  printf 'Worktree is dirty: %s\n' "$wt" >&2
  st "FAIL dirty-worktree"
  exit 1
fi

: > "$log"
: > "$raw_out"
: > "$summary"
mkdir -p "$J/nogh"

common=$(pgit -C "$wt" rev-parse --path-format=absolute --git-common-dir 2>> "$log") || { rc=$?; st "FAIL push-setup rc=$rc"; exit "$rc"; }
if ! job_repo=$(kovan_read_job_repo "$d") || ! kovan_select_repo "$job_repo" ||
  [[ -n "$requested_repo" && "$requested_repo" != "$job_repo" ]]; then
  st "FAIL repository selection does not match job"
  exit 1
fi
repository=$job_repo
if [[ -f "$d/repo" ]]; then
  if ! checkout_common=$(pgit -C "$checkout" rev-parse --path-format=absolute --git-common-dir 2>> "$log") ||
    [[ "$checkout_common" != "$common" ]] || ! kovan_read_base || [[ "$branch" == "$base_branch" ]]; then
    st "FAIL repository checkout or branch mismatch"
    exit 1
  fi
fi
if ! kovan_check_push_url --git-dir="$common" 2>> "$log"; then
  printf 'Expected exactly one push URL matching KOVAN_PUSH_URL or its default.\n' >> "$log"
  st "FAIL push-setup rc=1"
  exit 1
fi
# GIT_CONFIG_GLOBAL=/dev/null and GIT_CONFIG_NOSYSTEM=1 in push_head hide
# generic helpers from every scope, so refuse them instead of losing
# credentials at push time.
generic_helpers=()
mapfile -d '' -t generic_helpers < <(pgit config --global --includes --null --get-all credential.helper 2>/dev/null)
wait "$!" || [[ $? == 1 ]] || { rc=$?; st "FAIL push-setup rc=$rc"; exit "$rc"; }
system_generic_helpers=()
mapfile -d '' -t system_generic_helpers < <(pgit config --system --includes --null --get-all credential.helper 2>/dev/null)
wait "$!" || [[ $? == 1 ]] || { rc=$?; st "FAIL push-setup rc=$rc"; exit "$rc"; }
local_generic_helpers=()
# Read from the job worktree so an includeIf "onbranch:..." include is
# evaluated against the branch that will be pushed.
mapfile -d '' -t local_generic_helpers < <(pgit -C "$wt" config --local --includes --null --get-all credential.helper 2>/dev/null)
wait "$!" || [[ $? == 1 ]] || { rc=$?; st "FAIL push-setup rc=$rc"; exit "$rc"; }
# --worktree is fatal in a multi-worktree repository unless the extension is
# enabled, and git ignores config.worktree without it.
worktree_config=$(pgit -C "$wt" config --type=bool --get extensions.worktreeConfig 2>> "$log") || {
  rc=$?
  (( rc == 1 )) || { st "FAIL push-setup rc=$rc"; exit "$rc"; }
}
worktree_generic_helpers=()
if [[ "$worktree_config" == true ]]; then
  mapfile -d '' -t worktree_generic_helpers < <(pgit -C "$wt" config --worktree --includes --null --get-all credential.helper 2>/dev/null)
  wait "$!" || [[ $? == 1 ]] || { rc=$?; st "FAIL push-setup rc=$rc"; exit "$rc"; }
fi
for generic_helper in "${generic_helpers[@]}" "${system_generic_helpers[@]}" "${local_generic_helpers[@]}" "${worktree_generic_helpers[@]}"; do
  if [[ -n "$generic_helper" ]]; then
    printf 'A generic global credential.helper is not supported; scope the helper to the push URL (credential.<scheme>://<host>.helper).\n' >> "$log"
    st "FAIL push-setup rc=1"
    exit 1
  fi
done
kovan_snapshot_https_helpers "$push_url" || { rc=$?; st "FAIL push-setup rc=$rc"; exit "$rc"; }
push_credential_args=("${kovan_credential_args[@]}")

# Use the base recorded by run-job for a completed PR creation, ignoring fix events.
base_branch=
if [[ -f "$d/status" && ! -L "$d/status" ]]; then
  base_branch=$(awk -v job="$id" -v pr_prefix="pr=https://github.com/$repository/pull/" '
    $2 == job && $3 ~ /^#[0-9]+$/ {
      if ($4 == "fetched" && $5 ~ /^base=/) base[$3] = substr($5, 6)
      if ($4 == "DONE" && index($5, pr_prefix) == 1) pr_base = base[$3]
    }
    END { print pr_base }
  ' "$d/status") || base_branch=
fi
if [[ -z "$base_branch" ]] || ! pgit -C "$wt" check-ref-format "refs/heads/$base_branch"; then
  kovan_read_base "$wt" || base_branch=$(kovan_remote_head "$wt" 2>> "$log") || base_branch=
elif [[ "$base_branch" != "$branch" ]]; then
  base_check_rc=0
  kovan_remote_branch_exists "$wt" "$base_branch" 2>> "$log" || base_check_rc=$?
  if (( base_check_rc == 2 )); then
    st "WARN recorded base $base_branch gone on origin; using remote HEAD"
    base_branch=$(kovan_remote_head "$wt" 2>> "$log") || base_branch=
    if [[ "$base_branch" == "$branch" ]]; then base_branch=; fi
  fi
fi
fetch_refspecs=("+refs/heads/$branch:refs/remotes/origin/$branch")
fetched_base=
fetched_refs="the PR head"
if [[ -n "$base_branch" ]] && pgit -C "$wt" check-ref-format "refs/heads/$base_branch"; then
  if [[ "$base_branch" != "$branch" ]]; then
    fetch_refspecs=("+refs/heads/$base_branch:refs/remotes/origin/$base_branch" "${fetch_refspecs[@]}")
  elif [[ -f "$d/repo" ]]; then
    st "FAIL repository checkout or branch mismatch"
    exit 1
  fi
elif [[ -f "$d/repo" ]]; then
  st "FAIL sync rc=1"
  exit 1
else
  base_branch=
  st "WARN base branch unresolved; skipping base fetch"
fi
kovan_fetch_origin "$wt" "${fetch_refspecs[@]}" >> "$log" 2>&1 || { rc=$?; st "FAIL sync rc=$rc"; exit "$rc"; }
head_sha=$(pgit -C "$wt" rev-parse --verify "refs/remotes/origin/$branch^{commit}" 2>> "$log") || { rc=$?; st "FAIL sync rc=$rc"; exit "$rc"; }
if [[ -n "$base_branch" ]]; then
  base_sha=$(pgit -C "$wt" rev-parse --verify "refs/remotes/origin/$base_branch^{commit}" 2>> "$log") || { rc=$?; st "FAIL sync rc=$rc"; exit "$rc"; }
  fetched_base="base=$base_branch base_sha=$base_sha "
  fetched_refs="the base and PR head"
fi
pgit -C "$wt" merge -q --ff-only "$head_sha" >> "$log" 2>&1 || { rc=$?; st "FAIL sync rc=$rc"; exit "$rc"; }
if [[ "$(pgit -C "$wt" rev-parse HEAD 2>> "$log")" != "$head_sha" ]]; then
  st "FAIL local-ahead"
  exit 1
fi
before=$head_sha
st "fetched ${fetched_base}head=$branch head_sha=$head_sha"

push_refspec="HEAD:refs/heads/$branch"
objects=$(pgit -C "$wt" rev-parse --path-format=absolute --git-path objects 2>> "$log") || { rc=$?; st "FAIL push-setup rc=$rc"; exit "$rc"; }
object_format=$(pgit -C "$wt" rev-parse --show-object-format 2>> "$log") || { rc=$?; st "FAIL push-setup rc=$rc"; exit "$rc"; }

worker_active=1
owns_pid_file=1
worker_started_at=$(date -u +%FT%T.%NZ)
event_time=$worker_started_at st "start runner=$runner model=$model branch=$branch timeout=$fix_timeout kill_after=$worker_kill_after"

(
  exec 9>&-
  cd "$wt" || exit
  printf '%s\n' "$BASHPID" > "$pid_file"
  # The runner expands positional parameters inside the child shell.
  # shellcheck disable=SC2016
  exec env -u GH_TOKEN -u KOVAN_PROJECT_TOKEN -u GITHUB_TOKEN -u GH_ENTERPRISE_TOKEN -u GITHUB_ENTERPRISE_TOKEN \
    -u SSH_AUTH_SOCK -u GIT_CONFIG_PARAMETERS -u GIT_ASKPASS -u SSH_ASKPASS -u DOCKER_AUTH_CONFIG \
    GH_CONFIG_DIR="$J/nogh" GIT_TERMINAL_PROMPT=0 GIT_SSH_COMMAND=false \
    GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=credential.helper GIT_CONFIG_VALUE_0= \
    setsid timeout --kill-after="$worker_kill_after" "$fix_timeout" bash -c '
      p=$(cat "$2") || exit
      p=$(printf "%s\n\n%s" "$p" "The dispatcher has already fetched $5; do not run git fetch or pull. Finish by committing all changes in one commit with an imperative message. The worktree must be clean when you finish.")
      case "$0" in
        codex)    exec codex exec -m "$1" --dangerously-bypass-approvals-and-sandbox -C "$PWD" --add-dir "$4" -o "$3" "$p" ;;
        agy)      exec agy -p "$p" --model "$1" --dangerously-skip-permissions --add-dir "$4" > "$3" ;;
        opencode) exec opencode run --auto -m "$1" "$p" > "$3" ;;
        *)        printf "Unknown runner: %s\n" "$0" >&2; exit 2 ;;
      esac' "$runner" "$model" "$spec" "$raw_out" "$d" "$fetched_refs"
) </dev/null >> "$log" 2>&1 &
runner_pid=$!

rc=0
wait "$runner_pid" || rc=$?
kill -KILL -- "-$runner_pid" 2>/dev/null || true
runner_pid=
worker_finished_at=$(date -u +%FT%T.%NZ)
rm -f "$pid_file"
owns_pid_file=0
event_time=$worker_finished_at st "end rc=$rc"
worker_end_logged=1
record_round "$rc"
worker_active=0
write_summary

if (( rc != 0 )); then
  st "FAIL worker rc=$rc"
  if worker_status=$(pgit -C "$wt" status --porcelain --untracked-files=normal 2>> "$log") && [[ -n "$worker_status" ]]; then
    if save_dirty_patch 2>> "$log"; then
      st "dirty-worktree patch=$name.patch"
    else
      st "dirty-worktree patch-save-failed"
    fi
  fi
  exit "$rc"
fi
if ! after_branch=$(pgit -C "$wt" symbolic-ref --quiet --short HEAD 2>> "$log") || [[ "$after_branch" != "$branch" ]]; then
  st "FAIL branch-changed"
  exit 1
fi
if ! after_status=$(pgit -C "$wt" status --porcelain --untracked-files=normal 2>> "$log"); then
  st "FAIL git-status"
  exit 1
fi
if [[ -n "$after_status" ]]; then
  if save_dirty_patch 2>> "$log"; then
    st "FAIL dirty-worktree-after-run patch=$name.patch"
  else
    st "FAIL dirty-worktree-after-run"
  fi
  exit 1
fi
after=$(pgit -C "$wt" rev-parse --verify HEAD 2>> "$log") || { rc=$?; st "FAIL rev-parse rc=$rc"; exit "$rc"; }
if ! pgit -C "$wt" merge-base --is-ancestor "$before" "$after" 2>> "$log"; then
  st "FAIL history-rewritten"
  exit 1
fi
commits=$(pgit -C "$wt" rev-list --count "$before..$after" 2>> "$log") || { rc=$?; st "FAIL rev-list rc=$rc"; exit "$rc"; }
if [[ "$commits" == "0" ]]; then
  st "no-commit"
  report_no_commit
  exit 1
fi
push_head "$after" > "$push_log" 2>&1 || { rc=$?; st "FAIL push rc=$rc"; exit "$rc"; }

st "pushed commits=$commits head=$after"
exit 0
