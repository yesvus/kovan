#!/usr/bin/env bash
# Best-effort finished job worktree cleanup before dispatch.
set -uo pipefail
shopt -s nullglob

skip() {
  printf 'sweep-worktrees: %s\n' "$1" >&2
  exit 0
}

pgit() { git -c core.hooksPath=/dev/null -c core.fsmonitor=false "$@"; }

days=${KOVAN_WORKTREE_SWEEP_DAYS-2}
[[ $days =~ ^0*[1-9][0-9]*$ ]] ||
  skip 'KOVAN_WORKTREE_SWEEP_DAYS must be a positive integer'
min_age_seconds=$((10#$days * 86400))

batch=${1:-${KOVAN_BATCH_DIR:-.}}
[[ -n $batch ]] || skip 'batch directory unavailable'
batch=$(CDPATH= cd -P -- "$batch" 2>/dev/null && pwd -P) ||
  skip 'batch directory unavailable'
[[ $batch != //* ]] || batch=${batch:1}

[[ -d /proc/self/fd ]] && command -v readlink >/dev/null &&
  command -v xargs >/dev/null && command -v git >/dev/null ||
  skip 'required tools unavailable'

exec {lock}>>"$batch/.sweep-worktrees.lock" ||
  skip 'could not open batch lock'
flock -n -E 75 "$lock"
case $? in
  0) ;;
  75) skip 'batch sweep already running' ;;
  *) skip 'could not lock batch sweep' ;;
esac

# Snapshot visible cwd, fd and exe targets under the batch directory so any
# job with a live process touching its directory or worktree is kept.
declare -A in_use=()
while IFS= read -r -d '' target; do
  [[ $target == "$batch/"* ]] || continue
  relative=${target#"$batch/"}
  name=${relative%%/*}
  [[ -n $name ]] || continue
  in_use["$name"]=1
  if [[ $name == *' (deleted)' ]]; then
    name=${name%' (deleted)'}
    [[ -z $name ]] || in_use["$name"]=1
  fi
done < <(printf '%s\0' /proc/[0-9]*/cwd /proc/[0-9]*/fd/[0-9]* \
  /proc/[0-9]*/exe |
  xargs -0 -r readlink -z -- 2>/dev/null)

# Also detect live run-job.sh / run-fix.sh processes scoped to this batch.
if command -v python3 >/dev/null; then
  while IFS= read -r live_job; do
    [[ -n $live_job ]] && in_use["$live_job"]=1
  done < <(python3 -I - "$batch" "$$" <<'PY' 2>/dev/null
import os
import sys

batch = os.path.realpath(sys.argv[1])
self_pid = int(sys.argv[2])
skip_pids = {self_pid, os.getpid(), os.getppid()}

def env_batch(pid):
    try:
        with open(f"/proc/{pid}/environ", "rb") as f:
            raw = f.read()
    except OSError:
        return None
    for item in raw.split(b"\0"):
        if item.startswith(b"KOVAN_BATCH_DIR="):
            val = item.split(b"=", 1)[1].decode("utf-8", "surrogateescape")
            if val:
                return os.path.realpath(val)
    return None

for entry in os.listdir("/proc"):
    if not entry.isdigit():
        continue
    pid = int(entry)
    if pid in skip_pids:
        continue
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            args = [a.decode("utf-8", "surrogateescape") for a in f.read().split(b"\0") if a]
    except OSError:
        continue
    if not args:
        continue
    job_id = None
    script_path = None
    for idx, arg in enumerate(args):
        base = os.path.basename(arg)
        if base in ("run-job.sh", "run-fix.sh") and idx + 1 < len(args):
            script_path = arg
            job_id = args[idx + 1]
            break
    if not job_id or "/" in job_id or "\n" in job_id:
        continue
    eb = env_batch(pid)
    in_batch = False
    if eb is not None:
        in_batch = (eb == batch)
    else:
        if script_path and "/" in script_path:
            if os.path.realpath(os.path.dirname(script_path)) == batch:
                in_batch = True
        if not in_batch:
            try:
                cwd = os.path.realpath(os.readlink(f"/proc/{pid}/cwd"))
                if cwd == batch or cwd.startswith(batch + "/"):
                    in_batch = True
            except OSError:
                pass
    if in_batch:
        print(job_id)
PY
  )
fi

# Load locally recorded PR states from outcomes.jsonl if present.
declare -A outcome_by_job=()
declare -A outcome_by_pr=()
if [[ -f $batch/outcomes.jsonl && ! -L $batch/outcomes.jsonl ]] &&
   command -v python3 >/dev/null; then
  while IFS=$'\t' read -r kind key state; do
    case "$kind" in
      job) outcome_by_job["$key"]=$state ;;
      pr) outcome_by_pr["$key"]=$state ;;
    esac
  done < <(python3 -I - "$batch/outcomes.jsonl" <<'PY' 2>/dev/null
import json
import sys

valid = {"open", "merged", "closed"}
by_job = {}
by_pr = {}
try:
    with open(sys.argv[1], encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            state = None
            for key in ("pr_state", "state", "outcome"):
                val = row.get(key)
                if isinstance(val, str) and val.strip().lower() in valid:
                    state = val.strip().lower()
                    break
            if state is None and row.get("merged") is True:
                state = "merged"
            if state is None:
                continue
            job = row.get("job")
            if isinstance(job, str) and job and "\t" not in job and "\n" not in job:
                by_job[job] = state
            pr = row.get("pr")
            if isinstance(pr, str) and pr and "\t" not in pr and "\n" not in pr:
                by_pr[pr] = state
except OSError:
    pass

for key, val in by_job.items():
    print(f"job\t{key}\t{val}")
for key, val in by_pr.items():
    print(f"pr\t{key}\t{val}")
PY
  )
fi

read_marker_state() {
  local job_dir=$1 marker raw state
  for marker in "$job_dir/pr-state" "$job_dir/pr_state"; do
    if [[ -f $marker && ! -L $marker ]]; then
      IFS= read -r raw < "$marker" || raw=
      raw=${raw#"${raw%%[![:space:]]*}"}
      raw=${raw%"${raw##*[![:space:]]}"}
      state=${raw,,}
      case "$state" in
        open|merged|closed)
          printf '%s\n' "$state"
          return 0
          ;;
      esac
    fi
  done
  if [[ -f $job_dir/pr-merged && ! -L $job_dir/pr-merged ]]; then
    printf 'merged\n'
    return 0
  fi
  if [[ -f $job_dir/pr-closed && ! -L $job_dir/pr-closed ]]; then
    printf 'closed\n'
    return 0
  fi
  return 1
}

resolve_pr_state() {
  local job_dir=$1 job_name=$2 url=$3 state= raw=
  if state=$(read_marker_state "$job_dir"); then
    printf '%s\n' "$state"
    return 0
  fi
  if [[ -n ${outcome_by_pr["$url"]+yes} ]]; then
    printf '%s\n' "${outcome_by_pr["$url"]}"
    return 0
  fi
  if [[ -n ${outcome_by_job["$job_name"]+yes} ]]; then
    printf '%s\n' "${outcome_by_job["$job_name"]}"
    return 0
  fi
  if [[ -n ${KOVAN_PR_STATE_CMD:-} ]]; then
    if [[ -x $KOVAN_PR_STATE_CMD ]]; then
      raw=$("$KOVAN_PR_STATE_CMD" "$url" </dev/null 2>/dev/null) || raw=
    else
      local -a cmd=()
      read -r -a cmd <<< "$KOVAN_PR_STATE_CMD"
      if (( ${#cmd[@]} > 0 )); then
        raw=$("${cmd[@]}" "$url" </dev/null 2>/dev/null) || raw=
      fi
    fi
    raw=${raw%%$'\n'*}
    raw=${raw#"${raw%%[![:space:]]*}"}
    raw=${raw%"${raw##*[![:space:]]}"}
    state=${raw,,}
    case "$state" in
      open|merged|closed)
        printf '%s\n' "$state"
        return 0
        ;;
    esac
  fi
  printf 'open\n'
}

now=$(date -u +%s) || skip 'clock unavailable'
removed=0
declare -A pruned_checkouts=()

for job in "$batch"/*/; do
  job=${job%/}
  [[ ! -L $job && -d $job ]] || continue
  job_id=${job##*/}
  wt=$job/wt
  [[ ! -L $wt && -d $wt && -f $wt/.git && ! -L $wt/.git ]] || continue

  # Skip if any process is touching this job or running it in this batch.
  [[ -z ${in_use["$job_id"]+yes} ]] || continue

  # Skip if a job or fix pid file names a live process.
  pid_alive=0
  for pid_file in "$job"/*.pid; do
    [[ -f $pid_file && ! -L $pid_file ]] || continue
    read -r pid _ < "$pid_file" || continue
    if [[ $pid =~ ^[1-9][0-9]*$ ]] &&
       { [[ -d /proc/$pid ]] || kill -0 "$pid" 2>/dev/null; }; then
      pid_alive=1
      break
    fi
  done
  (( pid_alive )) && continue

  # Skip if a fix round currently holds the job lock.
  if [[ -f $job/.fix.lock && ! -L $job/.fix.lock ]]; then
    if ! ( exec {fix_lock}<"$job/.fix.lock" && flock -n "$fix_lock" ) 2>/dev/null; then
      continue
    fi
  fi

  # Verify status file exists, is older than the day limit, and ends on DONE pr=<url>.
  [[ -f $job/status && ! -L $job/status ]] || continue
  last_line=
  pr_url=
  job_finished=0
  while IFS= read -r line || [[ -n $line ]]; do
    [[ -n ${line//[[:space:]]/} ]] || continue
    last_line=$line
    read -r _stamp status_job status_issue status_event status_detail <<< "$line"
    if [[ $status_job == "$job_id" ]]; then
      case "$status_event" in
        DONE)
          if [[ $status_issue =~ ^#[0-9]+$ && $status_detail == pr=* ]]; then
            candidate_url=${status_detail%% *}
            candidate_url=${candidate_url#pr=}
            if [[ $candidate_url =~ ^https?://[^[:space:]]+$ ]]; then
              pr_url=$candidate_url
              job_finished=1
            else
              job_finished=0
            fi
          else
            job_finished=0
          fi
          ;;
        start|FAIL|SKIP|pushed|no-commit)
          job_finished=0
          ;;
      esac
    fi
  done < "$job/status"
  [[ -n $last_line && -n $pr_url && $job_finished -eq 1 ]] || continue

  read -r last_stamp _ <<< "$last_line"
  [[ $last_stamp =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]+)?(Z|[+-][0-9]{2}:?[0-9]{2})$ ]] ||
    continue
  last_epoch=$(TZ=UTC0 date -d "$last_stamp" +%s 2>/dev/null) || continue
  [[ $last_epoch =~ ^[0-9]+$ ]] || continue
  (( now - last_epoch >= min_age_seconds )) || continue

  # Verify worktree integrity and resolve its parent checkout.
  wt_real=$(CDPATH= cd -P -- "$wt" 2>/dev/null && pwd -P) || continue
  top=$(pgit -C "$wt" rev-parse --show-toplevel 2>/dev/null) || continue
  top_real=$(CDPATH= cd -P -- "$top" 2>/dev/null && pwd -P) || continue
  [[ $top_real == "$wt_real" ]] || continue
  common_dir=$(pgit -C "$wt" rev-parse --path-format=absolute --git-common-dir 2>/dev/null) ||
    continue
  common_dir=$(CDPATH= cd -P -- "$common_dir" 2>/dev/null && pwd -P) || continue
  if [[ $common_dir == */.git && -d ${common_dir%/.git} ]]; then
    checkout=${common_dir%/.git}
  else
    checkout=$common_dir
  fi
  [[ -n $checkout && $wt_real != "$checkout" ]] || continue

  # Skip dirty worktrees (staged, unstaged or untracked changes).
  wt_status=$(pgit -C "$wt" status --porcelain --untracked-files=normal 2>/dev/null) ||
    continue
  [[ -z $wt_status ]] || continue

  # Only remove when PR is confirmed merged or closed.
  pr_state=$(resolve_pr_state "$job" "$job_id" "$pr_url")
  [[ $pr_state == merged || $pr_state == closed ]] || continue

  # Remove under the batch git lock to avoid racing with run-job.sh setup.
  rc=0
  (
    exec {git_lock}>>"$batch/.git.lock" || exit 2
    flock -w 10 "$git_lock" || exit 2
    wt_status=$(pgit -C "$wt" status --porcelain --untracked-files=normal 2>/dev/null) ||
      exit 3
    [[ -z $wt_status ]] || exit 3
    pgit -C "$checkout" worktree remove -- "$wt" 2>/dev/null || exit 3
  ) || rc=$?
  case $rc in
    0)
      printf 'sweep-worktrees: removed %q\n' "$wt" >&2
      ((removed += 1))
      pruned_checkouts["$checkout"]=1
      ;;
    3)
      printf 'sweep-worktrees: kept %s: not clean at removal\n' "$job_id" >&2
      continue
      ;;
    *)
      printf 'sweep-worktrees: could not remove %q\n' "$wt" >&2
      ;;
  esac
done

for checkout in "${!pruned_checkouts[@]}"; do
  (
    exec {git_lock}>>"$batch/.git.lock" &&
      flock -w 10 "$git_lock" &&
      pgit -C "$checkout" worktree prune 2>/dev/null
  ) || :
done

printf 'sweep-worktrees: removed %d worktrees\n' "$removed" >&2
exit 0
