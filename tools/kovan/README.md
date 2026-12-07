# Kovan dispatch MCP

This source is not deployed. Deployment and orchestrator wiring are a later
slice. PostgreSQL lifecycle storage and recovery remain part of #2059.

The server serves JSON results over MCP stdio. `quota` reads current Prometheus
utilization. `route` previews the roster decision without starting a job.
`dispatch` checks the recorded plan window and provider headroom, reserves a
unique job directory, writes its scope and records the decision before
launching `run-job.sh`. It creates branch `day/<issue>-<date>` (or
`day/<issue>-<date>-<suffix>` when the 7th argument is given). Without a suffix,
a same-day re-dispatch uses the first free suffix from `-s2` to `-s9`. An
explicit suffix whose branch exists is refused. The job copies the tracked
issue's `area:*` labels to the PR, computes the deterministic risk floor using
`scripts/ci/pr_risk_floor.py` (or a batch-directory copy `pr_risk_floor.py`),
and applies `risk:low`, `risk:medium`, or `risk:high`. For a `risk:critical`
floor, it leaves the PR without a risk label and posts a comment for the
orchestrator to classify it. It records `owner-merge` in the PR body when a
rule file is touched and logs a warning if labeling fails. A model
override needs a reason and must pass the same quota checks. A failed launch
records a terminal failure and keeps the job directory for diagnosis.
Shell dispatch accepts `dispatch-job.sh <id> <issue> --class <task-class> [--suffix <name>] [--repo owner/name] [--base <branch>] < scope.md`, resolving runner and model through `routing.py` (`route(task_class, quota(KOVAN_PROMETHEUS_URL))`).
The explicit form `dispatch-job.sh <id> <issue> <runner> <model> [--suffix <name>] [--repo owner/name] [--base <branch>] < scope.md` remains supported as an override: it logs an `override` dispatch event in `events.log` (and `WARN override reason missing` if `KOVAN_OVERRIDE_REASON` is empty).
Both forms pass `KOVAN_TASK_CLASS` (`<task-class>` or `override`) to `run-job.sh`, which records `class=<task-class>` (or `class=override`) on the `start` line in `events.log` and `task_class` in `outcomes.jsonl`.
Pass `--suffix <name>` before `--repo` to choose the branch suffix (lowercase
letters, digits and hyphens, at most 16 characters).
The default is `yesvus/ops`. Shell jobs default to the selected checkout’s `origin/HEAD`, and fix rounds reuse the saved repository.
Before routing or claiming an issue, shell dispatch checks its labels in the selected repository. An issue labeled `needs-triage` adds a `SKIP needs-triage` event to `events.log` and exits successfully without starting a job or updating the issue. If the label lookup fails, dispatch exits with an error before claiming.
For an issue in a repository other than `yesvus/ops` that is not on the project, the dispatcher writes no issue status, so the legacy `in-progress` label is the only claim marker; the orchestrator checks that label and open PRs before queueing such an issue.
The base branch is read from the checkout’s `refs/remotes/origin/HEAD`, which
`git clone` creates. A checkout without it is refused with
`checkout default branch unavailable at origin/HEAD`. A stale value is not
detected: after the remote default branch changes, jobs keep branching from
the old base until the operator runs `git -C /workspace/<name> fetch origin`
and then `git -C /workspace/<name> remote set-head origin -a`.
`status` and `list` read existing batch files.
`events` and `wait_runs` also record stalls.
`fix` requires the same plan window and quota checks, uses the
`small-review-fix` route, and accepts a model override with a reason. It
writes a new `<job>/<name>.md` spec, records the routing choice, and returns
the selected runner and model. It refuses a fix name that matches an existing
file in the job directory, so helper output cannot overwrite the dispatch's
own logs.
`fix` refuses a call when it sees another fix holding the job lock. That
check is best-effort: the lock is released before the helper starts, so
two calls that arrive together can both be accepted. The helper then takes
the lock itself, runs the fixes one after another and records `queued`
for the one that waits. A failed launch is recorded in the batch event log
under the fix name.

The routing table records manual and escalation lanes for reference. Paired
executors try Codex first, then the listed agy alternative, then any external
fallback. The Mimo trial requires a verified one-file spec and stays manual.
The slice applies the Codex weekly exception without consulting the reset
calendar. OpenCode Go job caps, quota-error handling, issue selection, and
recording the approved check-in stay with the orchestrator. Select
`hard-problem` only after a failed escalation; it names the in-session Opus
subagent, so `route` and `dispatch` refuse it and the orchestrator runs that
escalation itself.

`dispatch` and `fix` share a batch lock for the capacity check and launch.
Each running job and fix round uses one slot. The server measures a wake as a
rolling window ending at the time of the check and counts job and fix start
events in `events.log` within that window. A launch awaiting its start event
also reserves room under the start cap until the helper records a start or
terminal event, or until the routing line leaves the rolling window, whichever
comes first. If either cap would be exceeded, the server refuses the call
with the limit and current count before reserving a job or writing a fix spec.

`list()` returns the existing job records in `jobs` and adds `capacity` with
`running`, `free`, `max_running`, `started_in_window` (recorded starts),
`max_new_per_wake`, and `window_seconds`. `awaiting_start` counts accepted
launches that have not yet recorded a start or terminal event. These caps
govern launches through the MCP server for this batch directory.

Set these environment variables for a local invocation.

| Variable | Value |
| --- | --- |
| `KOVAN_BATCH_DIR` | Existing batch directory with the normal `run-job.sh` inputs. |
| `KOVAN_PROMETHEUS_URL` | Prometheus HTTP(S) base URL (required by `routing.py` CLI and `dispatch-job.sh --class`). |
| `KOVAN_OVERRIDE_REASON` | Reason recorded in `events.log` when invoking `dispatch-job.sh` with explicit `<runner> <model>`. If empty, `dispatch-job.sh` logs `WARN override reason missing`. |
| `KOVAN_FIX_HELPER` | Absolute path to `run-fix.sh`. The detached helper runs in the batch directory with `KOVAN_BATCH_DIR` set, receives `<id> <name> <runner> <model>`, reads the spec from the job directory, and takes the job lock itself. |
| `KOVAN_INBOX_PR` | Optional long-lived inbox PR in `owner/repo#N` format. The orchestrator subscribes to its PR activity and sets this variable for the dispatcher. |
| `KOVAN_PLAN_STARTED_AT` | ISO 8601 timestamp with offset: 08:00 Europe/Istanbul on the plan date, for example `2026-11-29T08:00:00+03:00`. Set it only after that window's check-in PR merges, and leave it unset when the merge opens no window (a merge at or after the 08:00 that would close that window). Leave it unset to disable dispatch and fix launches. The guard closes the window at 08:00 Europe/Istanbul on the day after this value's local date, so never set it to the merge time. The server reads it once at startup, so set it and restart the server after the check-in PR merges. |
| `KOVAN_STALL_SECONDS` | Idle threshold in seconds for stall detection (default 900, allowed range 60 to 86400). |
| `KOVAN_TASK_CLASS` | Optional task class for the `start` event and outcome row: any task class in `routing.json`, `override`, or legacy `mechanical`, `docs`, `code`, `judgment`, `read-only`. Any other value is recorded as null. |
| `KOVAN_MAX_RUNNING` | Maximum concurrent jobs and fix rounds. Positive integer, default `8`. |
| `KOVAN_MAX_NEW_PER_WAKE` | Maximum job and fix starts per rolling window. Positive integer, default `10`. |
| `KOVAN_WAKE_SECONDS` | Rolling window in seconds. Integer from `60` to `86400`, default `900`. |

A job or fix round holds a running slot once it records a `start` event. Before that it holds a slot while its routing line, or for a job its first status line, is inside the rolling window; a fix queued in the current attempt also holds a slot while its job's `.fix.lock` is held and it has no terminal outcome. Once the window expires, a launch without a start releases its slot, and a queued fix releases its slot once its job's `.fix.lock` is no longer held.

Invalid capacity settings cause `dispatch`, `fix`, and `list` to refuse.

Run the hermetic core tests from the repository root without the MCP SDK.

```sh
python3 -m unittest discover -s tests -p 'test_kovan_*.py'
```

For local transport development, install the hashed wheel set on Linux arm64
with CPython 3.11, then run the module from the repository root.

```sh
python3 -m pip install --only-binary=:all: --require-hashes -r tools/kovan/requirements.txt
python3 -m tools.kovan.server
```

## Stacked PRs (pilot)

Use the [#2414 pilot](https://github.com/yesvus/ops/issues/2414) when a slice
depends on unmerged implementation in the same repository. Independent
changes target the default branch by default. Give each layer its own sub-issue, risk
label, required CI, and current-head Titiz review.

For shell dispatch, append `--base <parent-branch>` after any `--suffix`
and `--repo` options. Push the parent branch to the selected repository and
open a PR there whose head is the pushed parent commit. Kovan fetches and
verifies the commit before claiming the child issue, and refuses the job if
it cannot verify a matching open PR. It starts the worktree from the verified
commit and opens the child PR against the parent branch.

To create the same branch layout manually, run `git fetch origin` and
`git switch -c <child-branch> origin/<parent-branch>`. Push the child and
choose the parent branch as its base in the GitHub PR form. For a native
GitHub Stack, link the resulting PRs in parent-first order with
`gh stack link <parent-pr-url> <child-pr-url>` and verify the stack map on
GitHub. Kovan sets the PR base, and native stack membership is a separate
step. See the [GitHub CLI reference](https://docs.github.com/en/pull-requests/reference/stacked-prs-cli-commands#gh-stack-link).

When a parent changes, update the child onto its new base and verify the
child-only diff with fresh CI and current-head Titiz review. Merge from the
bottom up. After the parent merges, verify that the next PR targets the default branch
and retarget it if needed. Keep the closing keyword for the child sub-issue
so it closes when the child reaches the default branch. Pause the child if its parent is
abandoned. The `PR base warning` check flags any PR whose base is not the default
branch.

## Event stream

`events(since=0, wait_seconds=0, limit=200)` reads the append-only batch
`events.log` by cursor instead of tailing the file by hand.

- **Cursor rule:** the cursor is the 1-based line number of the last complete
  line read. Pass `since=0` to read from the start, and pass the returned
  `cursor` on the next call to read only newer lines. When `events.log` is
  missing and no stall is found, the result is `{"events": [], "cursor": 0}`.
  The stall scan may create `events.log`; a recorded stall is then returned
  with the cursor after it. A partially written last line (no
  trailing newline) is omitted and does not advance the cursor.
- **Bounded wait:** when no complete line exists after `since` and
  `wait_seconds > 0`, the tool polls `events.log` until at least one complete
  line appears or the wait expires. `wait_seconds` is capped at 30 seconds.
- **Refusals:** negative values, non-integers (`since`, `wait_seconds`,
  `limit`), `limit < 1`, non-regular `events.log`, a `since` beyond the end
  of `events.log`, and an invalid `KOVAN_STALL_SECONDS` are refused.
- **Event fields:** each item has `seq` (line number), `time`, `job`, `text`
  (the rest of the line, unchanged), `kind`, and `failed` (`true` for `fail`
  lines and any `rc=<non-zero>` token). Unknown or unstructured lines get
  `kind: "other"` and are returned without dropping them.

| `kind` | Matches in `text` |
| --- | --- |
| `start` | `#<issue> start ...` (`run-job.sh` job start) |
| `author_exit` | `#<issue> author rc=<n>` (`run-job.sh` author exit) |
| `done` | `#<issue> DONE ...` (`run-job.sh` completion with PR or `no-commits`) |
| `skip` | `#<issue> SKIP ...` (`run-job.sh` skipped claim/status) |
| `fail` | `#<issue> FAIL ...` or `<fix> FAIL ...` (`run-job.sh`, `run-fix.sh`, and `jobs.py` `FAIL launch`) |
| `warn` | `#<issue> WARN ...` or `<fix> WARN ...` (`run-job.sh` and `run-fix.sh` warnings) |
| `queued` | `<fix> queued` (`run-fix.sh` waiting for `.fix.lock`) |
| `fix_start` | `<fix> start ...` (`run-fix.sh` worker start) |
| `fix_end` | `<fix> end rc=<n>` (`run-fix.sh` worker exit) |
| `pushed` | `<fix> pushed ...` (`run-fix.sh` push succeeded) |
| `no_commit` | `<fix> no-commit` (`run-fix.sh` finished with zero commits) |
| `stalled` | `stalled job idle_seconds=<n> activity_ns=<mtime>` or `stalled fix=<name> idle_seconds=<n> activity_ns=<mtime>` |
| `other` | Any other line (including JSON dispatch/fix records and unstructured lines) |

Both tools check for stalls on each poll. A running job or fix round stalls
when its runner output and status activity have been idle for at least
`KOVAN_STALL_SECONDS` (default 900, allowed range 60 to 86400). Fix rounds
use their own logs, output, and status events. Each stall event records the
latest activity time in nanoseconds since the Unix epoch, so the same idle
episode is reported once across calls and server restarts. New activity
allows another report after the threshold elapses again.

## Waiting on runs

`wait_runs(runs, timeout_seconds=600, stall_seconds=None)` blocks until a job or fix round ends or stalls, so
the orchestrator can wait on running work instead of a timer. `runs` lists
`{"job_id": ..., "fix_name": ...}` entries (`fix_name` optional, 1 to 50
entries); `timeout_seconds` is 1 to 1800. The tool polls the batch files every
5 seconds and returns as soon as any listed run ends or stalls, or at the timeout.
`stall_seconds` overrides the environment threshold for this call. The tool
refuses invalid ids, unknown jobs, and unknown fixes. Its only write is a
stall event in `events.log`.
No webhook, listener or credential is involved. The caller's MCP request
timeout must exceed `timeout_seconds`.

The result is `{"runs": [...], "timed_out": bool}`, with one entry per listed
run: `job`, `fix`, `issue`, `pr`, `head` (the pushed head SHA, or null when the
record lacks it) and `outcome`. `outcome` is `done` (a PR was opened or a fix
was pushed), `failed`, `no_commit` (the run ended without a commit, including a
skipped job), `running`, or `stalled`. A stalled result also has
`idle_seconds` and `pending: false`.
`run-job.sh` records `head` in `outcomes.jsonl`; a fix round reports it as
`head=<sha>` on its `pushed` event. Older records without it return a null
`head`.

## Outcome records

`run-job.sh` appends one JSON row per finished job to the batch
`outcomes.jsonl`: `job`, `issue`, `repo`, `runner`, `model`, `outcome`, `stage`,
`started_at`, `finished_at`, `pr`, `head` and `exit_code`, followed by the KPI fields:

- `usage` — the object `job_usage.py` returns for the run (runner, job
  worktree, job start and end, runner home). It is null when the helper cannot
  be loaded or does not finish in 60 seconds, so a usage problem never blocks
  the row.
- `wall_seconds` — whole seconds from `started_at` to `finished_at`.
- `tier` — the roster tier of `model` from `tiers.py`: `mechanical`, `entry`,
  `mid` or `top`, or null for an unrouted model.
- `task_class` — `KOVAN_TASK_CLASS` when it is a task class from `routing.json`,
  `override`, or one of the five legacy classes, otherwise null.

`usage` and `tier` need `job_usage.py` and `tiers.py` next to `run-job.sh`.
The checkout copy has them; a batch-directory copy needs both files copied
alongside it. Without them those two fields are null.

Jobs and executed fix rounds also record:

- `tokens_in` and `tokens_out` — counts from the runner's local session data.
  Missing counts are null with a `tokens_reason` of `not_reported`,
  `usage_error` or `usage_unavailable`.
- `quota_delta` — onWatch utilization changes in percentage points, keyed by
  `quota_type`. The collector uses existing Prometheus scrapes before runner
  start and after one post-exit onWatch poll interval. Missing windows,
  observed resets and ambiguous series are omitted. The quota deadline is
  independent of token collection. An empty map with `quota_reason` set to
  `quota_timeout` indicates a timed-out sample. When sampling is interrupted
  or the helper fails, the quota field is null and `quota_reason` records why.
  Run the dispatcher with
  `KOVAN_PROMETHEUS_URL` set to the existing Prometheus base URL. Plan names,
  prices and window mappings are in [plans.yaml](../../docs/agents/plans.yaml).
- `estimated` — another Kovan job or fix round used the same provider during
  the measured interval. The corresponding deltas describe shared provider
  utilization and are excluded from attributed totals.

`rounds.jsonl` is a batch-level append log keyed by job, round name and start
time. Each executed attempt records its repository, runner, model, start and
finish, exit code, usage fields and the parent PR URL if known. Push status
remains in the batch events.

Claude Code subagents do not run through `run-job.sh`, so their row is
appended by `record_subagent.py BATCH_DIR --model M --issue N --started ISO
--finished ISO --outcome O [--pr URL] [--repo OWNER/NAME] [--job ID]`. It writes
runner `claude`, stage `author`, the repository (default `yesvus/ops`), one of
the job outcomes (`pr`, `no_change`, `failed`, `interrupted`), the issue, PR,
wall time, roster tier, exit code (0 for `pr` and `no_change`, 1 for `failed`,
130 for `interrupted`) and null token counts with `tokens_reason`
`not_reported` because a subagent reports no usage. A generated job ID is
`claude-<issue>-<started UTC>-<6 hex>`; an explicit `--job` is used unchanged.
`stats.py` counts the row next to the Tezgah runners, and `metrics.py` reads
its `stage` label like any other outcome row.

For batch copies, install `accounting.sh`, `run_accounting.py`, `job_usage.py`, `routing.py`,
`routing.json` and `stats.py` next to the shell runners to enable accounting.

With `KOVAN_INBOX_PR` set, jobs and fix rounds post one best-effort comment
after recording a terminal outcome. The comment contains the job ID, outcome,
issue, PR and short pushed head when available. Delivery uses the dispatcher's
existing GitHub identity and makes one bounded request per outcome. The local
records remain available through `wait_runs` if delivery fails. A batch-directory copy
needs `notify-inbox.sh` next to `run-job.sh` and `run-fix.sh`; without it no
comment is posted even when `KOVAN_INBOX_PR` is set.

When refreshing `run-job.sh` in a batch directory, copy `pr_risk_floor.py`
next to it. Without it, the job logs `WARN pr_risk_floor.py not found` and
the PR opens without a `risk:*` label.

## Run statistics

Run `tools/kovan/stats.py <batch-dir> --window YYYY-MM-DD` for Markdown or add
`--json` for structured output. The report reads `outcomes.jsonl` and
`events.log` and covers 08:00 to 08:00 Europe/Istanbul, with the night shift
starting at 17:00.

For merged-PR quota, pass `--merged-prs FILE` with one confirmed merged PR URL
per line. Stats joins fix rounds to the parent job's PR in the same batch.
The accounting section shows model token totals and observed exclusive quota
per model and per confirmed merged PR. Each median uses PRs with a measured
value for that window. Incomplete telemetry can make totals partial.

Counts, recorded outcomes and full durations belong to the period in which
the job or round started. Job p90 uses the nearest rank. Concurrency splits
active time across periods and divides by the full period length. For runs
without an end, it counts time only through the last recorded activity in
the batch. Undated unparsed lines contribute only to the whole-window total.

Use `--summary-dir DIR` to save the report as `DIR/YYYY-MM-DD.json`. See the
[window summary schema](../../docs/kovan-stats/README.md) for field definitions.

## Dispatch metrics

`tools/kovan/metrics.py` is a read-only Prometheus exporter that scans every `day-*` batch directory under the jobs root and reads each batch's `outcomes.jsonl` and per-job `status` files (without following symlinks) on each `GET /metrics` scrape.

Exported metrics:

- `kovan_job_outcomes{runner,model,outcome,stage}` — finished job outcome counts. This is a gauge recomputed from the records on disk on each scrape, so use it directly or with `delta()`, not `rate()`.
- `kovan_job_duration_seconds_sum{runner,model}` and `kovan_job_duration_seconds_count{runner,model}` — sum and count of finished job durations (`finished_at - started_at`, skipping missing, unparsable, or negative durations). These are gauges recomputed from the records on disk on each scrape, so use them directly or with `delta()`, not `rate()`.
- `kovan_jobs_running` — job directories with a `status` file, no `outcomes.jsonl` record in that batch, and a non-terminal latest status line (not containing ` DONE `, ` SKIP `, or ` FAIL `).
- `kovan_last_outcome_timestamp_seconds` — newest `finished_at` Unix timestamp across records (omitted when none exists).
- `kovan_metrics_read_errors` — count of problems met during the scrape: a missing or unreadable jobs root or batch listing, unreadable files, symlinks, non-regular files, invalid JSON lines, and outcome records skipped because a label field is missing or cannot be encoded as UTF-8.

Environment variables:

- `KOVAN_JOBS_ROOT` — directory containing `day-*` batch directories (default: `/workspace/jobs`).
- `KOVAN_METRICS_ADDR` — HTTP bind address (default: `127.0.0.1`).
- `KOVAN_METRICS_PORT` — HTTP bind port (default: `9477`).

The exporter is not deployed yet; deploying it is a separate, Owner-approved step tracked in #2080.

## Controller (inert)

`tools/kovan/controller.py` plans one dispatch tick from local inputs only: a
recorded board snapshot (`--board`, JSON list), the live job count
(`--running`), the concurrency and per-tick caps (`--cap`, `--tick-cap`) and
current provider quota (`--quota`, inline JSON). It makes no network, GitHub
or kubectl call and never invokes `dispatch-job.sh`.

An item is ready when its body has exactly one fenced `kovan-scope` block with
`runner` and `model` (or a `tier`) plus `allowed_files`, `acceptance`, `stop`
and `commit`. It is not ready in Triage, Waiting Human, In progress or In
review, with an open PR, without a `P0`-`P3` label, or with any of
`owner-decision`, `area:secrets`, `risk:critical` or `requires:*`. Scopes are
written once at triage; the planner only copies them.

Todo items are selected in board order, then Backlog items by priority and
board order. A runner whose provider `routing.quota_block` blocks is skipped
and reported. The output is JSON with `slots_free`, `dispatch`, `skipped` and
`idle`; each idle slot carries `no-ready`, `quota:<provider>` or `cap`.
`--dry-run` is required: without it the planner refuses, because activation is
an Owner step.

```sh
python3 -m tools.kovan.controller --board tests/fixtures/controller_board.json \
  --running 0 --quota '{}' --dry-run
```

## Executor GitHub broker

`dispatch-job.sh`, `run-job.sh` and `run-fix.sh` use `kgh` when `KOVAN_GITHUB_BROKER` is
non-empty. In broker mode, `run-job.sh` accepts only the repository default
branch as a base and rejects stacked bases before claiming the issue.
The client and broker use `KOVAN_BROKER_SOCKET` (default
`/run/kovan-gh/broker.sock`). Keep `kgh` and `github_broker.py` next to
batch copies of the scripts. The broker uses an HTTPS `KOVAN_OPENBAO_ADDR` and a
projected service account token at `KOVAN_BROKER_SA_TOKEN_FILE` (default
`/var/run/secrets/openbao/token`). A later deployment must isolate the broker
process and service account token from workers, give only the dispatcher
access to the socket, and provide checkout access for the broker.

| Action | Dispatcher call site |
| --- | --- |
| `issue-get` | Job context, status, claim label, status restoration check and area label lookup |
| `issue-comments` | Job context and latest claim lookup |
| `pulls-open` | Open PRs for job context and exact synced-head lookup before a fix report |
| `issue-comment` | Job claim, branch suffix, failure and no-change reports |
| `pr-comment` | Fix no-commit report and critical risk-floor note |
| `label-add` | Job fallback claim |
| `label-remove` | Job claim release after failure or successful move to review |
| `pr-labels-add` | Job area and risk-floor labels on the new PR |
| `issue-status` | Job claim, restoration and move to review. A 403 or 404 disables status writes and uses the label claim path |
| `pr-create` | Job PR from its `day/*` branch to the GitHub default branch |
| `push` | Job and fix branch publication. Workflow changes require an Owner push |

The broker uses the repository list in `repository.sh` and accepts
`in-progress`, `area:*`, and (on `pr-labels-add`) `risk:low`, `risk:medium`,
and `risk:high` labels for PRs created by the current broker process in the
same repository. Pushes use a single job ref and an isolated
Git configuration. The scripts still use their existing Git reads for
checkout setup and fix synchronization.

## Batch finish-time estimate

`tools/kovan/eta.py PLAN.json [--start ISO] [--slots 8] [--now ISO]` estimates
p50 and p90 finish times for a JSON plan of work items using default phase
durations (executor by task class, `gitops-required` CI, Titiz review, and
orchestrator review by risk tier).

Each item in `items` specifies `id`, `class` (`mechanical`, `docs`, `code`, or
`judgment`), `risk` (`low`, `medium`, `high`, or `critical`), and optional
`depends_on` item IDs. The scheduler list-schedules work over `--slots`
executor slots (default `8`), waits for each dependency to merge before its
dependent starts, and shifts `high` and `critical` merges that fall outside the
05:00–14:00 UTC day shift to the next 05:00 UTC. It prints a plain-text table
of start, p50 finish, and p90 finish times followed by overall p50/p90 finishes
and the critical path, and exits with code `2` on unknown dependencies or
cycles.

