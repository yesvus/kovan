#!/usr/bin/env bash
# Usage: dispatch-job.sh id issue (--class task-class | runner model) [--suffix name] [--repo owner/name] [--base branch] < scope.md
set -uo pipefail

id=${1:-}
refuse() {
  printf 'not dispatched %q: %s\n' "$id" "$1"
  exit 1
}

usage='expected id, issue and either --class task-class or runner and model, optionally followed by --suffix name, --repo owner/name and --base branch'
base_args=()
if (( $# >= 6 )) && [[ ${@: -2:1} == --base ]]; then
  [[ -n ${@: -1} ]] || refuse "$usage"
  base_args=(--base "${@: -1}")
  set -- "${@:1:$#-2}"
fi
repository=
have_suffix=0
suffix=
case $# in
  4) ;;
  6) case $5 in
       --suffix) [[ -n $6 ]] || refuse "$usage"; suffix=$6 have_suffix=1 ;;
       --repo) [[ -n $6 ]] || refuse "$usage"; repository=$6 ;;
       *) refuse "$usage" ;;
     esac ;;
  8) [[ $5 == --suffix && -n $6 && $7 == --repo && -n $8 ]] || refuse "$usage"
     suffix=$6 have_suffix=1 repository=$8 ;;
  *) refuse "$usage" ;;
esac
[[ -n $1 && -n $2 && -n $3 && -n $4 ]] || refuse "$usage"
if (( have_suffix )) && [[ ! $suffix =~ ^[a-z0-9][a-z0-9-]{0,15}$ ]]; then
  refuse 'invalid branch suffix'
fi
use_class=0
task_class=override
author_runner=
author_model=
if [[ $3 == --class ]]; then
  [[ $4 != --* ]] || refuse "$usage"
  use_class=1
  task_class=$4
else
  [[ $3 != --* ]] || refuse "$usage"
  author_runner=$3
  author_model=$4
  early_model=${author_model,,}
  early_model=${early_model##*/}
  [[ $early_model != gemini-4-carbon && $early_model != gemini-4-carbon-* ]] ||
    refuse 'model is not routed: gemini-4-carbon'
fi
runner_dir=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && pwd) ||
  refuse 'runner directory unavailable'
[[ $id =~ ^[a-z0-9][a-z0-9-]{0,30}$ && $id != nogh ]] || refuse 'invalid job id'
[[ $2 =~ ^[1-9][0-9]*$ ]] || refuse 'invalid issue number'
accept_timeout=${KOVAN_ACCEPT_TIMEOUT_SECONDS:-10}
[[ $accept_timeout =~ ^(0|[1-9][0-9]{0,8})$ ]] || refuse 'invalid acceptance timeout'

reviewer_runner=opencode
reviewer_model=opencode-go/deepseek-v4.1-flash
if [[ -n ${KOVAN_PREREVIEW:-} ]]; then
  if [[ $KOVAN_PREREVIEW == none ]]; then
    reviewer_runner=none
    reviewer_model=none
  else
    extra_reviewer=
    read -r reviewer_runner reviewer_model extra_reviewer <<< "$KOVAN_PREREVIEW"
    [[ -n $reviewer_runner && -n $reviewer_model && -z $extra_reviewer ]] ||
      refuse 'invalid KOVAN_PREREVIEW (expected none or "<runner> <model>")'
  fi
fi

batch=$(CDPATH= cd -- "${KOVAN_BATCH_DIR:-.}" 2>/dev/null && pwd) || refuse 'batch directory unavailable'
job=$batch/$id
[[ ! -e $job && ! -L $job ]] || refuse 'job directory already exists'

# Keep this list to the files every job reads. Accounting helpers stay
# optional: run-job.sh tolerates their absence and records usage as null.
runner=$runner_dir/run-job.sh
required_files=(
  "$runner" "$runner_dir"/{repository.sh,board.sh,accounting.sh}
  "$batch"/{author.md,review.md}
)
if [[ -n ${KOVAN_GITHUB_BROKER:-} ]]; then
  required_files+=("$runner_dir"/{kgh,github_broker.py})
fi
if (( use_class )); then
  required_files+=("$runner_dir"/routing.py)
fi
missing=
for file in "${required_files[@]}"; do
  if [[ ! -f $file || ! -r $file ||
        ( ( $file == "$runner" || $file == "$runner_dir/kgh" ) && ! -x $file ) ]]; then
    missing+=${missing:+, }${file##*/}
  fi
done
[[ -z $missing ]] || refuse "missing batch files: $missing" >&2

# shellcheck source=tools/kovan/repository.sh
source "$runner_dir/repository.sh" || refuse 'repository helper unavailable'
repository=${repository:-$kovan_default_repo}
kovan_select_repo "$repository" || refuse 'repository is not allow-listed'
# Keep the checkout checks ahead of GitHub access. The runner rechecks before claiming.
pgit() { git -c core.hooksPath=/dev/null -c core.fsmonitor=false "$@"; }
kovan_check_push_url -C "$checkout" 2>/dev/null || refuse 'checkout missing or push URL mismatch'
kovan_check_fetch_url -C "$checkout" 2>/dev/null || refuse 'origin fetch URL mismatch'
if [[ -n ${KOVAN_GITHUB_BROKER:-} ]]; then
  # The broker cannot read Project 5, so it cannot see Triage status: refuse instead of guessing.
  refuse 'issue status unavailable in broker mode'
else
  # shellcheck source=tools/kovan/board.sh
  # shellcheck disable=SC1091
  source "$runner_dir/board.sh" || refuse 'board helper unavailable'
  board_row=$(issue=$2 read_board_status) || refuse 'issue status unavailable'
  status=
  if [[ -n $board_row ]]; then
    # The helper returns one pipe-delimited row, or no output for an issue off the board.
    board_row_pattern='^(OPEN|CLOSED)\|[^|[:space:]]+\|[^|[:space:]]+\|[^|[:space:]]+\|[^|]*\|([^|=]+=[^|[:space:]]+)(\|[^|=]+=[^|[:space:]]+)*$'
    [[ $board_row != *$'\n'* && $board_row =~ $board_row_pattern ]] ||
      refuse 'issue status unavailable'
    IFS='|' read -r _ _ _ _ status _ <<< "$board_row"
  fi
fi
if [[ $status == Triage ]]; then
  printf '%s %s #%s SKIP triage\n' "$(date -u +%FT%TZ)" "$id" "$2" >> "$batch/events.log" ||
    refuse 'could not write skip event'
  printf 'skipped %s: triage\n' "$id"
  exit 0
fi
if (( use_class )); then
  # Keep stderr out of the parsed routing line and report its last message.
  route_log=$(mktemp "${TMPDIR:-/tmp}/kovan-routing.XXXXXX") ||
    refuse 'could not capture routing errors'
  trap 'rm -f -- "$route_log"' EXIT
  route_out=$(python3 -I "$runner_dir/routing.py" "$task_class" 2>"$route_log")
  route_status=$?
  if (( route_status )); then
    route_err=
    while IFS= read -r route_err_line; do
      [[ -n ${route_err_line//[[:space:]]/} ]] && route_err=$route_err_line
    done < "$route_log"
    [[ -n $route_err ]] || route_err="routing failed (exit $route_status)"
    refuse "$route_err"
  fi
  if [[ -s $route_log ]]; then
    cat -- "$route_log" >&2
  fi
  IFS=' ' read -r author_runner author_model route_reason <<< "$route_out"
  [[ -n $author_runner && -n $author_model ]] || refuse 'invalid routing output'
fi
model_name=${author_model,,}
model_name=${model_name##*/}
[[ $model_name != gemini-4-carbon && $model_name != gemini-4-carbon-* ]] ||
  refuse 'model is not routed: gemini-4-carbon'
# Explicitly clear setgid even when the batch directory has it set.
if ! mkdir -m 00700 -- "$job" 2>/dev/null; then
  if [[ -e $job || -L $job ]]; then
    refuse 'job directory already exists'
  fi
  refuse 'could not create job directory'
fi

discard_scope() {
  rm -f -- "$job/scope.md" "$job/repo" 2>/dev/null
  rmdir -- "$job" 2>/dev/null
  refuse "$1"
}

cat 2>/dev/null > "$job/scope.md" || discard_scope 'could not write scope'
[[ -s $job/scope.md ]] || discard_scope 'scope is empty'

printf '%s\n' "$repository" > "$job/repo" || discard_scope 'could not write repository'
command -v setsid >/dev/null && command -v nohup >/dev/null ||
  discard_scope 'setsid or nohup is unavailable'
sweep=$runner_dir/sweep-tmp.sh
if [[ -x $sweep ]]; then
  KOVAN_BATCH_DIR="$batch" "$sweep" < /dev/null ||
    printf 'dispatch: sweep-tmp.sh failed\n' >&2
fi
sweep_wt=$runner_dir/sweep-worktrees.sh
if [[ -x $sweep_wt ]]; then
  KOVAN_BATCH_DIR="$batch" "$sweep_wt" < /dev/null ||
    printf 'dispatch: sweep-worktrees.sh failed\n' >&2
fi
if (( ! use_class )); then
  override_reason=${KOVAN_OVERRIDE_REASON:-}
  override_trimmed=${override_reason#"${override_reason%%[![:space:]]*}"}
  override_trimmed=${override_trimmed%"${override_trimmed##*[![:space:]]}"}
  override_ts=$(date -u +%FT%TZ)
  override_json=$(python3 -I - "$2" "$author_runner" "$author_model" "$override_trimmed" <<'PY'
import json
import sys

issue, runner, model, reason = sys.argv[1:]
payload = {
    "action": "dispatch",
    "issue": int(issue) if issue.isdigit() else issue,
    "override": True,
    "runner": runner,
    "model": model,
    "reason": reason,
}
print(json.dumps(payload))
PY
  ) || discard_scope 'could not format override event'
  printf '%s %s #%s %s\n' "$override_ts" "$id" "$2" "$override_json" >> "$batch/events.log" ||
    discard_scope 'could not write override event'
  if [[ -z $override_trimmed ]]; then
    printf '%s %s #%s WARN override reason missing\n' "$override_ts" "$id" "$2" >> "$batch/events.log" ||
      discard_scope 'could not write override warning'
  fi
fi
# Open the log in the dispatching shell so a redirection failure is reported.
{
  if (( have_suffix )); then
    KOVAN_BATCH_DIR="$batch" KOVAN_TASK_CLASS="$task_class" setsid nohup "$runner" "$1" "$2" "$author_runner" "$author_model" "$reviewer_runner" "$reviewer_model" "$suffix" "${base_args[@]}" &
  else
    KOVAN_BATCH_DIR="$batch" KOVAN_TASK_CLASS="$task_class" setsid nohup "$runner" "$1" "$2" "$author_runner" "$author_model" "$reviewer_runner" "$reviewer_model" "${base_args[@]}" &
  fi
} 2>/dev/null > "$job/nohup" 2>&1 < /dev/null || discard_scope 'could not open job log'

runner_pid=$!
SECONDS=0
reason=
while :; do
  # Check liveness first so an exited runner's final status is read before cleanup.
  running=0
  kill -0 "$runner_pid" 2>/dev/null && running=1
  if [[ -z $reason && -f $job/status ]]; then
    while read -r timestamp status_id status_issue message; do
      [[ $status_id == "$id" && $status_issue == "#$2" ]] || continue
      case $message in
        start|start\ *)
          printf 'started %s\n' "$id"
          exit 0
          ;;
        SKIP|SKIP\ *|FAIL|FAIL\ *)
          reason=$message
          break
          ;;
      esac
    done < "$job/status"
  fi
  if (( ! running )); then
    wait "$runner_pid"
    reason=${reason:-runner exited without acceptance (exit $?)}
    break
  fi
  (( SECONDS < accept_timeout )) || break
  sleep 0.1
done

if [[ -n $reason ]]; then
  if kill -0 "$runner_pid" 2>/dev/null; then
    refuse "$reason (runner still reporting; job directory retained, cleanup pending)"
  fi
  # Setup normally removes failed worktrees itself. Preserve one if recovery failed.
  if [[ -e $job/wt || -L $job/wt ]]; then
    refuse "$reason (job directory retained with worktree)"
  fi
  rm -rf -- "$job" || refuse "$reason (could not remove job directory)"
  refuse "$reason"
fi
printf 'started %s (acceptance not yet confirmed)\n' "$id"
