#!/usr/bin/env bash
# Bounded pre-PR review and single fix pass for run-job.sh.
# Sourced by run-job.sh after accounting.sh; the sourcing runner provides job state.
# shellcheck disable=SC2154

prereview_status=
prereview_skip_reason=
prereview_findings=
prereview_fix_committed=

eval "accounting_record() $(declare -f record | tail -n +2)"
record() {
  accounting_record "$@" || return
  local -a write_budget=()
  [[ -z ${accounting_signal:-} ]] || write_budget=(timeout --kill-after=1 1)
  "${write_budget[@]}" flock "$J/.outcomes.lock" python3 -I - \
    "$J/outcomes.jsonl" "$id" "$started_at" \
    "$prereview_status" "$prereview_skip_reason" "$prereview_findings" "$prereview_fix_committed" \
    2>>"$d/report.log" <<'PY' || st "WARN prereview outcome update failed"
import json
import sys

ledger_path, job_id, started_at, status, skip_reason, findings, fix_committed = sys.argv[1:]
extra = {
    "prereview_status": status or None,
    "prereview_skip_reason": skip_reason or None,
    "prereview_findings": int(findings) if findings.isdigit() else None,
    "prereview_fix_committed": (
        True if fix_committed == "true" else False if fix_committed == "false" else None
    ),
}
try:
    with open(ledger_path, "r+b") as ledger:
        lines = ledger.read().splitlines(keepends=True)
        updated = False
        for idx in range(len(lines) - 1, -1, -1):
            try:
                row = json.loads(lines[idx])
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("job") == job_id and row.get("started_at") == started_at:
                row.update(extra)
                lines[idx] = (json.dumps(row) + "\n").encode("utf-8")
                updated = True
                break
        if updated:
            ledger.seek(0)
            ledger.writelines(lines)
            ledger.truncate()
except FileNotFoundError:
    pass
PY
}

discard_worktree_changes() {
  local target_sha=$1
  pgit -C "$wt" checkout -q -f "$br" >> "$log" 2>&1 || :
  pgit -C "$wt" reset --hard -q "$target_sha" >> "$log" 2>&1 || :
  pgit -C "$wt" clean -fdq >> "$log" 2>&1 || :
}

discard_prereview_fix() {
  local target_sha=$1 backup=$2 reason=$3
  discard_worktree_changes "$target_sha"
  if [[ -n "$backup" ]]; then
    cp -- "$backup" "$d/summary.md" 2>> "$log" || :
    rm -f -- "$backup" 2>> "$log" || :
  fi
  st "prereview fix discarded committed=false reason=$reason"
}

run_prereview() {
  local orig_after=$after
  local prereview_timeout=${KOVAN_PREREVIEW_TIMEOUT:-10m}
  # `timeout 0` disables the limit, so reject zero values and require a nonzero digit.
  if [[ ! "$prereview_timeout" =~ ^[0-9]+(\.[0-9]+)?[smhd]?$ || ! "$prereview_timeout" =~ [1-9] ]]; then
    st "WARN prereview timeout invalid; using 10m"
    prereview_timeout=10m
  fi

  if [[ -z "$rt" || "$rt" == none || -z "$rm" || "$rm" == none ]]; then
    prereview_status=skipped
    prereview_skip_reason=disabled
    st "prereview skipped reason=disabled"
    return 0
  fi

  local diff_file=$d/prereview.diff
  if ! pgit -C "$wt" diff "$base...$orig_after" > "$diff_file" 2>> "$log"; then
    prereview_status=skipped
    prereview_skip_reason=diff_failed
    st "prereview skipped reason=diff_failed"
    return 0
  fi
  if [[ ! -s "$diff_file" ]]; then
    prereview_status=skipped
    prereview_skip_reason=empty_diff
    st "prereview skipped reason=empty_diff"
    return 0
  fi

  if [[ -n ${KOVAN_PROMETHEUS_URL:-} && -f "$tool_dir/routing.py" ]]; then
    local quota_detail quota_rc=0
    quota_detail=$(python3 -I - "$tool_dir" "$rt" "$rm" <<'PY' 2>>"$log"
import os
import sys

tool_dir, runner, model = sys.argv[1:]
sys.path.insert(0, tool_dir)
import routing

prom_url = os.environ.get("KOVAN_PROMETHEUS_URL", "").strip()
if not prom_url or runner not in routing.QUOTA_RUNNERS:
    sys.exit(0)
try:
    usage = routing.quota(prom_url)
except routing.Refused as exc:
    print(str(exc))
    sys.exit(2)
reason = routing.quota_block({"runner": runner, "model": model}, usage)
if reason:
    print(reason)
    sys.exit(1)
PY
    ) || quota_rc=$?
    if (( quota_rc == 1 )); then
      prereview_status=skipped
      prereview_skip_reason=quota_blocked
      st "prereview skipped reason=quota_blocked${quota_detail:+ ($quota_detail)}"
      return 0
    elif (( quota_rc != 0 )); then
      prereview_status=skipped
      prereview_skip_reason=quota_unavailable
      st "prereview skipped reason=quota_unavailable${quota_detail:+ ($quota_detail)}"
      return 0
    fi
  fi

  local prompt_template=
  if [[ -r "$tool_dir/pre-pr-review.md" ]]; then
    prompt_template=$tool_dir/pre-pr-review.md
  elif [[ -r "$J/pre-pr-review.md" ]]; then
    prompt_template=$J/pre-pr-review.md
  fi

  local review_prompt=$d/prereview-prompt.md
  local review_out=$d/prereview.out
  : > "$review_out"
  {
    if [[ -n "$prompt_template" ]]; then
      cat -- "$prompt_template"
    else
      printf '%s\n' \
        "Review the branch diff below for concrete correctness, security, and scope findings only." \
        "For each finding, output one bullet: - <file>:<line>: <problem and fix>." \
        "If there are no concrete findings, output the single word NONE and nothing else."
    fi
    printf '\n## Scope\n\n'
    head -c 20000 "$d/scope.md"
    printf '\n\n## Branch diff (%s...HEAD)\n\n```diff\n' "$base"
    head -c 80000 "$diff_file"
    printf '\n```\n'
    local diff_bytes
    diff_bytes=$(wc -c < "$diff_file")
    if (( diff_bytes > 80000 )); then
      printf '\n(Diff truncated at 80000 bytes; full diff is at %s)\n' "$diff_file"
    fi
  } > "$review_prompt" 2>> "$log"

  st "prereview start reviewer=$rt:$rm"
  start_runner "$rt" "$rm" "$review_prompt" "$review_out" "$prereview_timeout"
  local review_rc=0
  wait "$runner_pid" || review_rc=$?
  kill -KILL -- "-$runner_pid" 2>/dev/null || true
  runner_pid=

  local rev_branch rev_head rev_changes
  rev_branch=$(pgit -C "$wt" symbolic-ref --quiet HEAD 2>> "$log" || :)
  rev_head=$(pgit -C "$wt" rev-parse --verify HEAD 2>> "$log" || :)
  rev_changes=$(pgit -C "$wt" status --porcelain 2>> "$log" || :)
  if [[ "$rev_branch" != "refs/heads/$br" || "$rev_head" != "$orig_after" || -n "$rev_changes" ]]; then
    discard_worktree_changes "$orig_after"
  fi

  if (( review_rc == 124 || review_rc == 137 )); then
    prereview_status=skipped
    prereview_skip_reason=timeout
    st "prereview skipped reason=timeout"
    return 0
  elif (( review_rc != 0 )); then
    prereview_status=skipped
    prereview_skip_reason=reviewer_failed
    st "prereview skipped reason=reviewer_failed"
    return 0
  fi

  local findings_count
  findings_count=$(python3 -I - "$review_out" <<'PY' 2>>"$log"
import re
import sys
from pathlib import Path

text = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").strip()
if text.startswith("```"):
    lines = text.splitlines()
    if len(lines) >= 2 and lines[-1].strip() == "```":
        text = "\n".join(lines[1:-1]).strip()
if not text or re.fullmatch(r"none\.?", text, re.I):
    print(0)
    sys.exit(0)
lines = [line.strip() for line in text.splitlines() if line.strip()]
bullets = [line for line in lines if re.match(r"^(?:[-*]|\d+[.)])\s+\S", line)]
if bullets:
    print(len(bullets))
    sys.exit(0)
file_lines = [line for line in lines if re.search(r"[A-Za-z0-9_./-]+:\d+", line)]
if file_lines:
    print(len(file_lines))
    sys.exit(0)
print(1)
PY
  ) || findings_count=0
  [[ "$findings_count" =~ ^[0-9]+$ ]] || findings_count=0

  prereview_status=ran
  prereview_findings=$findings_count
  prereview_fix_committed=false
  st "prereview done findings=$prereview_findings"

  if (( prereview_findings == 0 )); then
    return 0
  fi

  local summary_backup=
  if [[ -f "$d/summary.md" ]]; then
    summary_backup=$(mktemp "$d/summary-before-prereview.XXXXXX") 2>> "$log" || summary_backup=
    if [[ -n "$summary_backup" ]] && ! cp -- "$d/summary.md" "$summary_backup" 2>> "$log"; then
      rm -f -- "$summary_backup" 2>> "$log" || :
      summary_backup=
    fi
  fi

  local fix_prompt=$d/prereview-fix.md
  local fix_out=$d/prereview-fix.out
  : > "$fix_out"
  {
    printf '%s\n' \
      "You are running one bounded pre-PR fix pass on branch $br for issue #$issue in $wt." \
      "Verify each finding below against the code and the original scope." \
      "- Fix verified findings, run the relevant checks/tests, and commit your fix on branch $br." \
      "- If a finding is wrong or out of scope, refute it concisely in $d/summary.md instead of changing code." \
      "- Leave the worktree completely clean before exiting; any uncommitted changes will be discarded." \
      "- Keep $d/summary.md updated and concise."
    printf '\n## Original scope\n\n'
    head -c 20000 "$d/scope.md"
    printf '\n\n## Pre-PR review findings\n\n'
    head -c 40000 "$review_out"
    printf '\n'
  } > "$fix_prompt" 2>> "$log"

  st "prereview fix start author=$at:$am"
  start_runner "$at" "$am" "$fix_prompt" "$fix_out" "$prereview_timeout"
  local fix_rc=0
  wait "$runner_pid" || fix_rc=$?
  kill -KILL -- "-$runner_pid" 2>/dev/null || true
  runner_pid=
  worker_finished_at=$(date -u +%FT%T.%NZ)

  if (( fix_rc != 0 )); then
    local fix_reason=exit_$fix_rc
    if (( fix_rc == 124 || fix_rc == 137 )); then
      fix_reason=timeout
    fi
    discard_prereview_fix "$orig_after" "$summary_backup" "$fix_reason"
    return 0
  fi

  local fix_branch fix_changes fix_after fix_count
  fix_branch=$(pgit -C "$wt" symbolic-ref --quiet HEAD 2>> "$log" || :)
  fix_changes=$(pgit -C "$wt" status --porcelain 2>> "$log" || :)
  fix_after=$(pgit -C "$wt" rev-parse --verify HEAD 2>> "$log" || :)
  if [[ "$fix_branch" != "refs/heads/$br" ]]; then
    discard_prereview_fix "$orig_after" "$summary_backup" wrong_branch
    return 0
  fi
  if [[ -n "$fix_changes" ]]; then
    discard_prereview_fix "$orig_after" "$summary_backup" dirty_worktree
    return 0
  fi
  if [[ -z "$fix_after" ]] || ! pgit -C "$wt" merge-base --is-ancestor "$base" "$fix_after" ||
    ! pgit -C "$wt" merge-base --is-ancestor "$orig_after" "$fix_after"; then
    discard_prereview_fix "$orig_after" "$summary_backup" bad_ancestry
    return 0
  fi
  fix_count=$(pgit -C "$wt" rev-list --count "$base..$fix_after" 2>> "$log" || printf '0')
  if [[ "$fix_count" == 0 ]]; then
    discard_prereview_fix "$orig_after" "$summary_backup" no_commits
    return 0
  fi

  [[ -z "$summary_backup" ]] || rm -f -- "$summary_backup" 2>> "$log" || :
  if [[ "$fix_after" != "$orig_after" ]]; then
    after=$fix_after
    prereview_fix_committed=true
    st "prereview fix done committed=true head=$after"
  else
    st "prereview fix done committed=false reason=no_commit"
  fi
}
