#!/usr/bin/env bash
# Sourced by the job and fix launchers.

accounting_read() {
  local destination=$1 budget=$2
  shift 2
  local fd value status=0 has_line=0
  # The builtin read lets the launcher handle signals while the sampler runs.
  exec {fd}< <(exec timeout --kill-after=1 "$budget" python3 -I - "$tool_dir" "${HOME:-}" "$@" 9>&- <<'PYTHON'
import json
import sys

tools, home, mode, runner, worktree, start, end, batch, job, name = sys.argv[1:]
sys.path.insert(0, tools)
if mode == "usage":
    from job_usage import job_usage

    result = job_usage(runner, worktree, start, end, home)
else:
    from run_accounting import quota_fields

    result = quota_fields(batch, job, name or None, runner, start, end)
print(json.dumps(result))
PYTHON
)
  accounting_pid=$!
  IFS= read -r value <&"$fd" && has_line=1
  wait "$accounting_pid" || status=$?
  exec {fd}<&-
  accounting_pid=
  if (( status == 0 && has_line )); then
    printf -v "$destination" '%s' "$value"
  fi
  return "$status"
}

cancel_accounting() {
  accounting_signal=1
  if [[ -n ${accounting_pid:-} ]]; then
    kill -TERM "$accounting_pid" 2>/dev/null || :
  fi
}

collect_accounting() {
  local runner=$1 start=$2 end=$3 name=$4 log=$5
  accounting_usage=${accounting_usage:-null}
  if [[ -n ${accounting_signal:-} ]]; then
    accounting_quota='{"quota_delta":null,"quota_reason":"signal","estimated":false}'
    return
  fi
  accounting_usage=null
  if ! accounting_read accounting_usage 60 usage "$runner" "$wt" "$start" "$end" "$J" "$id" "$name" 2>>"$log"; then
    printf 'WARN usage helper failed; usage recorded as null\n' >> "$log"
  fi
  accounting_quota='{"quota_delta":null,"quota_reason":"worker_not_started","estimated":false}'
  if [[ -n ${worker_started_at:-} ]]; then
    accounting_quota='{"quota_delta":null,"quota_reason":"quota_helper_failed","estimated":false}'
    local budget=125 collected_at=$SECONDS status=0
    accounting_read accounting_quota "$budget" quota "$runner" "$wt" "$start" "$end" "$J" "$id" "$name" 2>>"$log" || status=$?
    if (( status == 124 || (status == 137 && SECONDS - collected_at >= budget) )); then
      accounting_quota='{"quota_delta":{},"quota_reason":"quota_timeout","estimated":false}'
    fi
  fi
}

accounting_hold_signals() {
  trap 'accounting_held_signal=2' INT
  trap 'accounting_held_signal=15' TERM
  trap 'accounting_held_signal=1' HUP
}

accounting_restore_signals() {
  local saved_traps=$1 signal
  eval "$saved_traps"
  for signal in INT TERM HUP; do
    if [[ $saved_traps$'\n' != *" SIG$signal"$'\n'* ]]; then
      trap - "$signal"
    fi
  done
  if [[ -n $accounting_held_signal ]]; then
    kill -s "$accounting_held_signal" "$$"
  fi
}

record() {
  local finished record_rc=0 inbox_outcome saved_traps accounting_held_signal=
  local -a write_budget=()
  [[ -z ${accounting_signal:-} ]] || write_budget=(timeout --kill-after=1 1)
  finished=$(date -u +%FT%TZ)
  collect_accounting "$at" "${worker_started_at:-$started_at}" "${worker_finished_at:-$finished}" "" "$d/report.log"
  # Bash can run a pending trap before the writer's status is checked.
  saved_traps=$(trap -p INT TERM HUP)
  accounting_hold_signals
  "${write_budget[@]}" flock "$J/.outcomes.lock" python3 -I - "$id" "$issue" "$at" "$am" "$1" "$2" \
    "$started_at" "$finished" "${3:-}" "${4:-}" "$accounting_usage" "$accounting_quota" \
    "${KOVAN_TASK_CLASS:-}" "$tool_dir" "$repository" "${rc:-}" "$J/outcomes.jsonl" >> "$J/outcomes.jsonl" 2>>"$d/report.log" <<'PY' || record_rc=$?
import json
import sys
from datetime import datetime

fields = "job issue runner model outcome stage started_at finished_at pr head".split()
values = sys.argv[1:]
row = dict(zip(fields, values))
try:
    with open(values[16], "rb") as ledger:
        for line in ledger:
            try:
                previous = json.loads(line)
            except ValueError:
                continue
            if isinstance(previous, dict) and all(
                previous.get(key) == row[key] for key in ("job", "started_at")
            ):
                sys.exit(0)
except FileNotFoundError:
    pass
row["repo"] = values[14]
row["exit_code"] = int(values[15]) if values[15] else None
row["pr"] = row["pr"] or None
row["head"] = row["head"] or None
try:
    usage = json.loads(values[10])
except ValueError:
    usage = None
row["usage"] = usage if isinstance(usage, dict) else None
try:
    started = datetime.fromisoformat(row["started_at"].replace("Z", "+00:00"))
    finished = datetime.fromisoformat(row["finished_at"].replace("Z", "+00:00"))
    row["wall_seconds"] = max(0, int((finished - started).total_seconds()))
except ValueError:
    row["wall_seconds"] = None
# A batch copy may lack the helper module; the row is still written.
sys.path.insert(0, values[13])
try:
    from tiers import tier_for
except Exception as error:  # noqa: BLE001 - the tier is informational
    print(f"WARN tiers helper unavailable; tier recorded as null: {type(error).__name__}", file=sys.stderr)
    tier_for = None
row["tier"] = tier_for(row["model"]) if tier_for else None
allowed_task_classes = {
    "mechanical", "docs", "code", "judgment", "read-only", "override",
    "exact-spec", "small-review-fix", "bulk-mechanical", "mechanical-multi-file",
    "web-research", "needs-judgment", "hard-problem", "orchestrator-only", "pr-review",
}
try:
    with open(f"{values[13]}/routing.json", encoding="utf-8") as routing_file:
        allowed_task_classes.update(json.load(routing_file).get("tasks", ()))
except (OSError, ValueError, AttributeError):
    pass
row["task_class"] = values[12] if values[12] in allowed_task_classes else None
quota = values[11]
usage = row["usage"] or {}
row.update(tokens_in=usage.get("input_tokens"), tokens_out=usage.get("output_tokens"),
           tokens_reason="not_reported" if usage else "usage_unavailable")
if usage.get("status") == "error":
    row["tokens_reason"] = "usage_error"
if row["tokens_in"] is not None and row["tokens_out"] is not None:
    row["tokens_reason"] = None
row.update(json.loads(quota))
prefix = ""
try:
    with open(values[16], "rb") as ledger:
        ledger.seek(0, 2)
        if ledger.tell() > 0:
            ledger.seek(-1, 2)
            if ledger.read(1) != b"\n":
                prefix = "\n"
except FileNotFoundError:
    pass
print(prefix + json.dumps(row))
PY
  if (( record_rc == 0 )); then
    outcome_recorded=1
  fi
  accounting_restore_signals "$saved_traps"
  (( record_rc == 0 )) || return "$record_rc"
  if [[ -z ${accounting_signal:-} && -n ${KOVAN_INBOX_PR:-} && -x "$tool_dir/notify-inbox.sh" ]]; then
    case "$1" in
      pr) inbox_outcome=done ;;
      no_change) inbox_outcome=no_commit ;;
      failed) inbox_outcome=failed ;;
      *) inbox_outcome= ;;
    esac
    if [[ -n "$inbox_outcome" ]]; then
      "$tool_dir/notify-inbox.sh" "$id" job "$inbox_outcome" "$repository" "$issue" \
        "${3:-}" "${4:-}" 2>>"$d/report.log" || :
    fi
  fi
}

record_round() {
  local finished=$worker_finished_at record_rc=0 saved_traps accounting_held_signal=
  local -a write_budget=()
  [[ -z ${accounting_signal:-} ]] || write_budget=(timeout --kill-after=1 1)
  collect_accounting "$runner" "$worker_started_at" "$finished" "$name" "$log"
  saved_traps=$(trap -p INT TERM HUP)
  accounting_hold_signals
  "${write_budget[@]}" flock "$J/.rounds.lock" python3 -I - "$id" "$name" "$repository" \
    "$runner" "$model" "$worker_started_at" "$finished" "$1" "$d/status" \
    "$accounting_usage" "$accounting_quota" "$J/rounds.jsonl" >> "$J/rounds.jsonl" 2>> "$log" <<'PYTHON' || record_rc=$?
import json
from pathlib import Path
import re
import sys

job, name, repo, runner, model, start, end, rc, status, usage, quota, ledger_path = sys.argv[1:]
try:
    with open(ledger_path, "rb") as ledger:
        for line in ledger:
            try:
                previous = json.loads(line)
            except ValueError:
                continue
            if isinstance(previous, dict) and (
                previous.get("job"), previous.get("round"), previous.get("started_at")
            ) == (job, name, start):
                sys.exit(0)
except FileNotFoundError:
    pass
row = dict(job=job, round=name, repo=repo, runner=runner, model=model,
           started_at=start, finished_at=end, exit_code=int(rc), pr=None, usage=json.loads(usage))
path = Path(status)
try:
    if path.is_file() and not path.is_symlink():
        for line in path.read_text(errors="replace").splitlines():
            match = re.fullmatch(r"\S+ " + re.escape(job) + r" #\d+ DONE pr=("
                                 + re.escape(f"https://github.com/{repo}/pull/")
                                 + r"[1-9]\d*)(?: .*)?", line)
            if match:
                row["pr"] = match[1]
except OSError:
    pass
usage = row["usage"] or {}
row.update(tokens_in=usage.get("input_tokens"), tokens_out=usage.get("output_tokens"),
           tokens_reason="not_reported" if usage else "usage_unavailable")
if usage.get("status") == "error":
    row["tokens_reason"] = "usage_error"
if row["tokens_in"] is not None and row["tokens_out"] is not None:
    row["tokens_reason"] = None
row.update(json.loads(quota))
prefix = ""
try:
    with open(ledger_path, "rb") as ledger:
        ledger.seek(0, 2)
        if ledger.tell() > 0:
            ledger.seek(-1, 2)
            if ledger.read(1) != b"\n":
                prefix = "\n"
except FileNotFoundError:
    pass
print(prefix + json.dumps(row))
PYTHON
  if (( record_rc == 0 )); then
    round_recorded=1
  fi
  accounting_restore_signals "$saved_traps"
  if (( record_rc != 0 )); then
    st "WARN round accounting failed"
  fi
}
