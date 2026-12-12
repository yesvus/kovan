# Kovan pipeline bottleneck metrics

[Issue #2473](https://github.com/yesvus/ops/issues/2473) tracks continuous
measurement of wall-clock time spent in each stage of a Kovan PR so serial
bottlenecks are identified from Prometheus and Grafana data rather than
estimates. The same per-stage durations feed the ETA table tracked in #2469.

## Design constraints

- **No new credentials beyond one read-only proxy Role.** Reuse existing scrape
  targets (`kovan-metrics` on Tezgah `:9477`, native ARC pods in
  `arc-system:8080`, `titiz` `:8790`) and the existing control-plane host user
  `gh` CLI textfile collector pattern (`scripts/arc/queue_exporter.py`). The
  only addition is the read-only `/phases` proxy credential in the collection
  table below.
- **No new database, proxy, or gateway.** Reuse existing Prometheus, Grafana,
  `node_exporter` textfile collection, and on-disk Kovan batch files.
- **Strict low cardinality.** Never label Prometheus series with `pr`, `issue`,
  `job`, `run_id`, `session`, `request`, `sha`, `branch`, or `actor` IDs. Every
  label value must come from a small allowlist (`repo`, `stage`, `phase`,
  `runner_label`, `runner`, `model`, `outcome`, `action`, `reason`, `component`,
  `window`, `quantile`).
- **Fail closed on collection errors.** Collectors keep their prior sample or
  increment an error gauge rather than reporting zero wait on API or read
  failure, paired with staleness alerts.

## Existing exporters and gaps

| Exporter | Scrape / path | Existing metrics | Gap for #2473 |
| --- | --- | --- | --- |
| `tools/kovan/metrics.py` (`kovan-metrics` sidecar, `apps/tezgah/deployment.yaml` `:9477`) | `apps/tezgah/kovan-metrics-servicemonitor.yaml`, reads `/workspace/jobs/day-*` | `kovan_job_outcomes`, `kovan_job_duration_seconds_{sum,count}`, `kovan_jobs_running`, `kovan_last_outcome_timestamp_seconds`, `kovan_metrics_read_errors` | Duration is gauge sum/count (no histogram buckets for p50/p90); `rounds.jsonl` and `events.log` queue/refusal records are not read. |
| Native ARC (`arc-controller-native`, `arc-listeners-native`) | `cluster/observability/values.yaml` (`arc-system:8080`, `gha_.*`) | `gha_job_startup_duration_seconds_bucket`, `gha_job_execution_duration_seconds_bucket`, `gha_assigned_jobs`, `gha_max_runners`, `gha_started_jobs_total`, `gha_completed_jobs_total` | Job-level only; does not aggregate PR-level "head pushed → all required checks finished". |
| `scripts/arc/queue_exporter.py` (`arc-github-queue.service` on the control-plane host) | `<node-exporter textfile directory>/arc_github_queue.prom` via `node-exporter` | `arc_github_queue_jobs`, `arc_github_queue_oldest_seconds`, `arc_github_queue_wait_p95_seconds`, `arc_github_queue_wait_samples`, `arc_github_queue_sample_timestamp_seconds` | `LANES["ops"]` lists `arc-ops-smoke` and `arc-ops-<worker-host>` (a worker node) but omits the control-plane host's `arc-ops-<control-plane-host>` (`cluster/auto-registrations/arc-ops-<control-plane-host>.yaml`, used by `.github/workflows/secret-scanning.yml`); exports only wait p95 (no p50/p90 or job run time). |
| Titiz (`<Titiz metrics endpoint>/metrics`) | `job="titiz"` in `cluster/observability/values.yaml`, reads `TITIZ_DB=/data/titiz.db` | `titiz_queue_depth`, `titiz_runs_total`, `titiz_unposted_runs`, `titiz_last_run_timestamp_seconds`, `titiz_last_posted_timestamp_seconds`, `titiz_stop_budget_required_seconds` | No per-review duration histogram (queue vs. run vs. total). |

`kovan_jobs_running` counts only live job directories: subdirectories of `day-*`
not yet recorded in `outcomes.jsonl` whose `status` file's last non-`WARN` line
is non-terminal (none of `DONE`, `SKIP`, `FAIL`, `pushed`, `no-commit`, or
`dirty-worktree`) and whose `status` file modification time is within
`MAX_RUNNING_AGE_SECONDS` (7200 s: the 100 m `run-job.sh` timeout plus a 20 m
margin; `run-fix.sh` defaults to 30 m). This excludes abandoned job directories
that exited without writing a terminal line as well as finished fix rounds whose
last line is `pushed`, `no-commit`, or `dirty-worktree`.

## Per-stage specification

Histogram buckets for long-lived HTTP exporters (`kovan-metrics`, `titiz`):
`30, 60, 120, 300, 600, 1200, 1800, 3600, 7200, 14400, 28800, 86400, +Inf`
seconds (13 buckets covering 30s to 24h). Because `tools/kovan/metrics.py`
rescans `day-*` directories on disk, counters keep an in-process monotonic
accumulator keyed by `(batch, job, record_offset)` so pruning old batch
directories does not reset them mid-process. Across a restart, the exporter
persists its cumulative counter totals and the last processed record offset
per source file in `metrics-state.json` in the batch directory
(`<batch>/metrics-state.json`), written atomically (temporary file then
rename), reloads it at start, and only adds records past the saved offset, so
already-counted records that were pruned can never make a counter decrease.
If `metrics-state.json` is missing, the exporter starts from zero and
Prometheus treats it as a counter reset, which `increase()` handles. One-shot
textfile collectors emit bounded rolling-window (`window="24h"` and
`window="7d"`) `quantile` (`"0.5"`, `"0.9"`), `_sum`, and `_count` gauges,
matching the `arc_github_queue_wait_p95_seconds` pattern.

### 1. Queue wait (issue ready → job dispatched)

- **Data source:**
  - Dispatch time: `<batch>/events.log` dispatch JSON line written by
    `tools/kovan/jobs.py` (`_start_job`: `{"action": "dispatch", "issue": ...}`)
    and `started_at` in `<batch>/outcomes.jsonl`.
  - Ready time: add an optional `queued_at` timestamp and `wait_reason`
    (`slot`, `quota`, `none`) recorded in `events.log` when the orchestrator
    queues an issue or when `tools/kovan/jobs.py` refuses a dispatch on
    `capacity.check()` (`KOVAN_MAX_RUNNING`, `KOVAN_MAX_NEW_PER_WAKE`) or
    onWatch quota (`tools/kovan/routing.py`).
  - Batch without `queued_at`: Stage 1 does not call GitHub. The queue wait is
    recorded as unknown, counted in
    `kovan_stage_unknown_total{stage="queue",reason="no_queued_at"}`, and left
    out of the queue histogram. A GitHub-events backfill is out of scope.
- **Proposed metrics** (exported by `tools/kovan/metrics.py`):
  - `kovan_pipeline_queue_wait_seconds` (`histogram`; labels: `repo`,
    `reason` in `{slot, quota, none}`)
  - `kovan_pipeline_dispatch_refusals_total` (`counter`; labels: `reason` in
    `{slot, wake_cap, quota, window_closed}`)
  - `kovan_stage_unknown_total` (`counter`; labels: `stage`, `reason` in
    `{no_queued_at}`)
- **Collection:** Local read of `/workspace/jobs/day-*/events.log` inside the
  `kovan-metrics` sidecar. No credentials.

### 2. Executor run (dispatch → PR opened)

- **Data source:** `/workspace/jobs/day-*/outcomes.jsonl` written by
  `tools/kovan/accounting.sh` (`record()`). Exact fields: `started_at`,
  `finished_at`, `wall_seconds` (`finished_at - started_at`), `outcome` (`pr`,
  `no_change`, `failed`), `stage`, `runner`, `model`, `repo`.
- **Proposed metrics** (exported by `tools/kovan/metrics.py`; existing
  `kovan_job_*` gauges remain unchanged):
  - `kovan_pipeline_executor_duration_seconds` (`histogram`; labels: `repo`,
    `runner`, `model`, `outcome`). Lead-time queries select `outcome="pr"`.
- **Collection:** Local read of `/workspace/jobs/day-*/outcomes.jsonl` inside
  the `kovan-metrics` sidecar. No credentials.

### 3. CI wait (PR head pushed → all required checks finished)

- **Data source:**
  - Runner-level queue and run latency (existing, real-time): native ARC
    metrics `gha_job_startup_duration_seconds_bucket`,
    `gha_job_execution_duration_seconds_bucket`, `gha_assigned_jobs`, and
    `gha_max_runners` (`arc-listeners-native`, `arc_scale_set` in
    `{arc-ops-smoke, arc-ops-<worker-host>, arc-ops-<control-plane-host>}`), plus
    `scripts/arc/queue_exporter.py` (`GET /repos/yesvus/{repo}/actions/runs`
    and `/actions/runs/{run_id}/jobs`, using job `labels`, `runner_name`,
    `created_at`, `started_at`, `completed_at`).
  - PR-level wall clock: GitHub REST API
    `GET /repos/{owner}/{repo}/commits/{head_sha}/check-runs` (same complete
    snapshot check as `scripts/dora_report.py:check_runs_for_pr()`, filtering
    required GitHub Actions checks such as `gitops-required`) paired with
    `GET /repos/{owner}/{repo}/actions/runs/{run_id}/jobs` for runner label
    attribution. Start is `head_pushed_at` (PR `created_at` for initial head,
    or the push/commit event timestamp for fix heads); end is
    `max(completed_at)` across required checks. Split into `total`, `queue`
    (`started_at - created_at`), and `run` (`completed_at - started_at`).
- **Proposed metrics:**
  - Reuse native `gha_*` and `arc_github_queue_jobs{repository,arc_scale_set}`
    for live runner queue depth and saturation.
  - Extend `scripts/arc/queue_exporter.py` (adding `arc-ops-<control-plane-host>` for the
    control-plane host to `LANES["ops"]`):
    - `arc_github_queue_wait_seconds_quantile{repository,arc_scale_set,quantile="0.5"|"0.9"}`
    - `arc_github_job_run_seconds_quantile{repository,arc_scale_set,quantile="0.5"|"0.9"}`
  - New GitHub PR-lifecycle textfile collector:
    - `kovan_pipeline_ci_wait_seconds_quantile{repo,component="total"|"queue"|"run",runner_label,quantile="0.5"|"0.9",window="24h"|"7d"}`
    - `kovan_pipeline_ci_wait_seconds_sum{repo,component,runner_label,window="24h"|"7d"}`
    - `kovan_pipeline_ci_wait_seconds_count{repo,component,runner_label,window="24h"|"7d"}`
    (`runner_label` allowlist: `arc-ops-smoke`, `arc-ops-<worker-host>`, `arc-ops-<control-plane-host>`,
    `github-hosted`, `other`).
- **Collection:** Native ARC scrape (no credentials) + the control-plane host
  user systemd timer invoking `/usr/bin/gh api` and writing atomically to
  `<node-exporter textfile directory>/` (same credential boundary as
  `arc-github-queue.service`).

### 4. Titiz review (head pushed → Titiz review on that head)

- **Data source:**
  - End-to-end (immediate, via GitHub PR-lifecycle textfile collector):
    `GET /repos/{owner}/{repo}/commits/{head_sha}/check-runs` (Titiz check run
    `completed_at`) and `GET /repos/{owner}/{repo}/pulls/{number}/reviews`
    (`user.login == "titiz-ai[bot]"` and `commit_id == head_sha`,
    `submitted_at`) minus `head_pushed_at`.
  - In-service queue vs. LLM run split (from Titiz run ledger): Titiz reads
    `TITIZ_DB=/data/titiz.db` (`cluster/titiz/deployment.yaml`) and exposes
    Prometheus metrics on `<Titiz metrics endpoint>/metrics`
    (`job="titiz"`).
- **Proposed metrics:**
  - From GitHub PR-lifecycle textfile collector:
    - `kovan_pipeline_titiz_review_seconds_quantile{repo,quantile="0.5"|"0.9",window="24h"|"7d"}`
    - `kovan_pipeline_titiz_review_seconds_sum{repo,window="24h"|"7d"}`
    - `kovan_pipeline_titiz_review_seconds_count{repo,window="24h"|"7d"}`
  - From Titiz `/metrics` (optional follow-up in `yesvus/titiz`, no scrape
    config change required):
    - `titiz_review_duration_seconds` (`histogram`; labels: `repo`,
      `phase="queue"|"run"|"total"`, `outcome`)
- **Collection:** The control-plane host `gh api` textfile timer (immediate)
  and existing in-cluster `job="titiz"` scrape. No new credentials.

### 5. Orchestrator review (Titiz done → merge or fix dispatch)

- **Data source:**
  - Start (`titiz_done_at`): Titiz review `submitted_at` (or check-run
    `completed_at`) on `head_sha` from GitHub API.
  - End (`orchestrator_action_at`), whichever occurs first after `titiz_done_at`:
    - Direct merge: PR `merged_at` from `GET /repos/{owner}/{repo}/pulls/{number}`
      (when not preceded by Owner assignment).
    - Fix dispatched: next `{"action": "fix", ...}` timestamp in
      `<batch>/events.log` (or next `rounds.jsonl` `started_at` for that `pr`,
      or next commit push timestamp on the PR branch from GitHub
      `/issues/{number}/timeline`).
    - Assigned to Owner: `assigned` event (`assignee.login == "yesvus"`) from
      `GET /repos/{owner}/{repo}/issues/{number}/events`. Ending Stage 5 at
      Owner assignment avoids double-counting with Stage 7.
- **Proposed metrics** (from GitHub PR-lifecycle textfile collector):
  - `kovan_pipeline_orchestrator_review_seconds_quantile{repo,outcome="merged"|"fix_dispatched"|"owner_assigned",quantile="0.5"|"0.9",window="24h"|"7d"}`
  - `kovan_pipeline_orchestrator_review_seconds_sum{repo,outcome,window="24h"|"7d"}`
  - `kovan_pipeline_orchestrator_review_seconds_count{repo,outcome,window="24h"|"7d"}`
- **Collection:** The control-plane host `gh api` textfile timer. No new
  credentials.

### 6. Fix rounds (count and duration)

- **Data source:** `/workspace/jobs/day-*/rounds.jsonl` written by
  `tools/kovan/accounting.sh` (`record_round()`, called from
  `tools/kovan/run-fix.sh`). Exact fields: `job`, `round`, `repo`, `runner`,
  `model`, `started_at`, `finished_at`, `exit_code`, `pr`. Companion push
  outcome (`pushed`, `no_commit`, `fail`) is in `<batch>/events.log`.
- **Proposed metrics** (exported by `tools/kovan/metrics.py`):
  - `kovan_pipeline_fix_round_duration_seconds` (`histogram`; labels: `repo`,
    `runner`, `model`, `outcome`). The exporter maps the raw `events.log` push
    outcome `fail` to the metric label value `failed`; `pushed` and `no_commit`
    map unchanged.
  - `kovan_pipeline_fix_rounds_per_pr` (`histogram`; buckets:
    `0, 1, 2, 3, 5, 10, +Inf`; labels: `repo`, `runner`, `model`). The PR set
    and its `(runner, model)` labels come from the first `outcomes.jsonl`
    record for each `(repo, pr)` (the job that opened the PR, not fix-round
    jobs; empty `runner` or `model` values become `unknown`, bounded by
    `MAX_LABEL_LENGTH`), and every such PR with no `rounds.jsonl` row observes
    `0`. Mean fix rounds per PR by executor model is
    `sum by (runner, model) (kovan_pipeline_fix_rounds_per_pr_sum) / sum by (runner, model) (kovan_pipeline_fix_rounds_per_pr_count)`.
  - `kovan_pipeline_fix_rounds_total` (`counter`; labels: `repo`, `runner`,
    `model`, `outcome`)
- **Collection:** Local read of `/workspace/jobs/day-*/rounds.jsonl` and
  `events.log` inside `kovan-metrics` sidecar using existing bounded-read
  guards (`O_NOFOLLOW`, `MAX_TOTAL_BYTES`). No credentials.

### 7. Owner wait (PR assigned to the Owner → Owner action)

- **Data source:** GitHub REST API, using the same timeline pattern as
  `scripts/dora_report.py:fetch_human_spans()`:
  - `GET /repos/{owner}/{repo}/issues/{number}/events`: `assigned` event with
    `assignee.login == "yesvus"` (start); `labeled` (`approved`), `unassigned`,
    `merged`, or `closed` event with `actor.login == "yesvus"` (end).
  - `GET /repos/{owner}/{repo}/pulls/{number}/reviews`: review with
    `user.login == "yesvus"` and `state` in `{"APPROVED", "CHANGES_REQUESTED"}`
    (`submitted_at` as end if earlier than merge).
- **Proposed metrics** (from GitHub PR-lifecycle textfile collector):
  - `kovan_pipeline_owner_wait_seconds_quantile{repo,action="merged"|"approved"|"changes_requested"|"unassigned"|"closed",quantile="0.5"|"0.9",window="24h"|"7d"}`
  - `kovan_pipeline_owner_wait_seconds_sum{repo,action,window="24h"|"7d"}`
  - `kovan_pipeline_owner_wait_seconds_count{repo,action,window="24h"|"7d"}`
  - `kovan_pipeline_owner_wait_open_prs{repo}` (`gauge` — currently assigned PRs
    awaiting Owner action)
  - `kovan_pipeline_owner_wait_oldest_seconds{repo}` (`gauge` — age of oldest
    PR awaiting Owner action)
  - `kovan_pipeline_stage_share_ratio{repo,stage,window="24h"|"7d"}` (`gauge`).
    GitHub timeline data does not cover queue wait, executor run or fix-round
    duration, so those phases come from Tezgah-local `events.log` and
    `rounds.jsonl` through the following data path:
    - The `kovan-metrics` sidecar (which already reads `/workspace/jobs`)
      serves a read-only JSON document of per-job phase intervals at
      `GET /phases` on its existing metrics port (`:9477`). Each record holds
      `repo`, `batch`, `job_id`, `issue`, `pr`, `phase`, `start` and `end`
      (RFC3339; `end` is null while the phase is open). `batch` is the batch
      directory name (for example `day-20261126`); `job_id` is the job
      directory name inside it, the `job` field in that batch's
      `outcomes.jsonl` and `rounds.jsonl`. A `job_id` is caller-supplied and
      unique only within one batch directory, so a later batch can reuse an id
      for the same repo and issue. The join key for open and pre-PR records is
      `(repo, batch, job_id, issue)`, and the outcome row behind a phase record
      is the one for the same attempt (same batch and job id, latest attempt
      start), the row `tools/kovan/jobs.py:run_state()` selects as the current
      attempt.
      Queue wait and executor run start before a PR exists, so `pr` stays null
      while no PR exists yet. The sidecar resolves `pr` from the matching
      `outcomes.jsonl` row before returning records, because that file is local
      to the sidecar and the documented response carries only phase records;
      once `pr` is set, the collector joins the records to the GitHub timeline
      through it. A null `pr` therefore means no PR exists yet, and the
      collector skips that record and picks it up on a later scrape once `pr`
      resolves. The document carries no secrets and no log text.
    - The control-plane host collector `scripts/kovan/pipeline_github_exporter.py`
      fetches it through the Kubernetes API service proxy
      (`kubectl get --raw /api/v1/namespaces/tezgah/services/kovan-metrics:metrics/proxy/phases`),
      joins it in memory with the GitHub timeline phases, and exports only the
      aggregate gauges. No PR id leaves the collector. The read-only credential
      this proxy call needs is specified in the collection table.
    - If the fetch fails, the collector skips the share and ETA gauges for that
      run (it does not export partial values) and sets
      `kovan_pipeline_phase_fetch_ok` to `0`.
    The collector lays each PR's phases on one timeline, attributes every
    overlap once (rule below), divides each stage's attributed time by the PR's
    end-to-end lead time, and exports only the mean share per `{repo, stage}`
    over the window.
  - Attribution rule: wherever two or more phases overlap (for example CI,
    Titiz review and orchestrator review), the overlapping time is attributed
    once, to the phase that ends last (the one on the critical path), so a PR's
    shares sum to 100 %.
  - `merge_wait` phase: from the latest of CI green, Titiz pass and Owner
    approval (when the PR needs one) to the merge. It is attributed to Stage 7
    for PRs that need Owner action and otherwise to the orchestrator merge step
    (Stage 5).
  - Any lead time that no phase covers goes to an explicit `unattributed`
    share, so each PR's shares still sum to 100 %.
  - `kovan_pipeline_remaining_seconds_quantile{repo,stage,quantile="0.5"|"0.9",window="7d"}`
    (`gauge` — for each completed PR and each stage, the remaining duration from
    entering that stage to merge)
- **Collection:** The control-plane host `gh api` textfile timer, plus the
  read-only `/phases` proxy fetch listed in the collection table. Collector
  freshness is
  exposed via `kovan_pipeline_github_sample_timestamp_seconds{repo}` and
  `kovan_pipeline_github_collector_duration_seconds`.

## Weekly/rolling view, Grafana dashboard, and ETA table (#2469)

Add a `kovan-pipeline-bottlenecks` PrometheusRule group (`interval: 5m`) in
`cluster/observability/values.yaml` that normalizes all seven stages into two
uniform recording rules keyed by `{repo, stage}`:

- `kovan_pipeline:stage_duration_p50_seconds{repo,stage}` (7d rolling p50)
- `kovan_pipeline:stage_duration_p90_seconds{repo,stage}` (7d rolling p90)

A dedicated Grafana dashboard
(`cluster/observability/grafana-dashboards/dashboards/kovan-bottlenecks.json`,
linked from `kovan.json`) renders:

1. **Bottleneck share (7d rolling):** stacked share of total lead time by
   `stage` (`kovan_pipeline_stage_share_ratio`).
2. **Stage latency table and trend (24h / 7d):** p50 and p90 per `stage`.
3. **CI split and runner queue depth:** `arc_github_queue_jobs`,
   `gha_assigned_jobs` vs. `gha_max_runners`, and queue vs. run quantiles for
   `arc-ops-smoke`, `arc-ops-<worker-host>` and `arc-ops-<control-plane-host>` runners.
4. **Fix rounds and Owner backlog:** `kovan_pipeline_fix_rounds_per_pr` and
   `kovan_pipeline_owner_wait_{open_prs,oldest_seconds}`.
5. **Collector health:** `up{job=~"kovan-metrics|titiz"}` and sample ages for
   `arc_github_queue_sample_timestamp_seconds` and
   `kovan_pipeline_github_sample_timestamp_seconds`.

For #2469, the same PR-lifecycle collector computes, for each completed PR and
each stage, the remaining duration from entering that stage to merge, and
exports
`kovan_pipeline_remaining_seconds_quantile{repo,stage,quantile="0.5"|"0.9",window="7d"}`
(`gauge`); the ETA table (#2469) reads that gauge over `KOVAN_PROMETHEUS_URL`.
A PR that enters a stage more than once yields one sample per visit (that
visit's entry time to merge); the ETA for a PR currently in a re-entered stage
uses its latest entry.
Per-stage quantiles are not additive: if CI's p90 is 40 minutes and Titiz
review's p90 is 30 minutes, only a PR slow in both reaches 70 minutes, a joint
tail far rarer than 10 %, so the sum overstates the real end-to-end p90.

## Collection credentials and paths

| Collector | Runtime location | Auth / credential | Scrape mechanism |
| --- | --- | --- | --- |
| `tools/kovan/metrics.py` | Tezgah `kovan-metrics` sidecar (`:9477`) | None (read-only mount of `/workspace/jobs`) | Existing `apps/tezgah/kovan-metrics-servicemonitor.yaml` |
| Native ARC listeners | `arc-system` pods (`:8080`) | None (in-cluster pod scrape) | Existing `arc-listeners-native` in `cluster/observability/values.yaml` |
| Titiz `/metrics` | `titiz` pod (`:8790`) | None (reads local `/data/titiz.db`) | Existing `job="titiz"` in `cluster/observability/values.yaml` |
| `scripts/arc/queue_exporter.py` + `scripts/kovan/pipeline_github_exporter.py` (GitHub phases) | Control-plane host systemd user timers (5m cadence) | Existing authenticated `/usr/bin/gh` CLI | Existing `node-exporter` textfile directory `<node-exporter textfile directory>/` |
| `scripts/kovan/pipeline_github_exporter.py` (`/phases` fetch) | Control-plane host systemd user timer (`kubectl get --raw .../proxy/phases`) | Read-only kubeconfig for a dedicated collector ServiceAccount (see below) | Kubernetes API service proxy, no Prometheus scrape target |

The `/phases` fetch cannot use the in-cluster scrape and needs its own
credential, because the control-plane host timer runs outside the cluster. The
minimal RBAC
is a namespaced `Role` in `tezgah` with `verbs: ["get"]` on
`resources: ["services/proxy"]` and `resourceNames: ["kovan-metrics:metrics"]`
limited to the `kovan-metrics` Service and its `metrics` port, the name form
the API server authorizes for the proxy path. A `RoleBinding` in `tezgah` binds
that Role to a dedicated ServiceAccount used only by this collector; the
timer's kubeconfig carries that ServiceAccount's token and nothing wider. This
is a proposal to implement with the collector slice: this document creates no
Role, binding, ServiceAccount or secret, and the collector slice carries the
ready manifest for review.

The GitHub PR-lifecycle collector caps API calls per run (last 7d closed/merged
PRs plus open PRs, bounded page limits matching `scripts/arc/queue_exporter.py`,
no per-commit fan-out beyond active/recent Kovan PRs) and retains the previous
`.prom` file on any API error. Once `yesvus-orchestrator` (#2322) is live, the
same collector script can optionally move in-cluster behind that read-only
token without changing metric names.

## Implementation slice plan

Slices 1, 2, and 3 touch disjoint files and repositories and can run in
parallel immediately after this design merges. Slice 4 depends on the metric
names above (and can be drafted in parallel, then synced once Slices 1–2 are
live).

1. **Slice 1 — Local Kovan exporter (`yesvus/ops`, `tools/kovan/` + `tests/`):**
   Extend `tools/kovan/metrics.py` with `rounds.jsonl` scanning, in-process
   monotonic histograms (`kovan_pipeline_executor_duration_seconds`,
   `kovan_pipeline_fix_round_duration_seconds`,
   `kovan_pipeline_fix_rounds_per_pr`, `kovan_pipeline_queue_wait_seconds`),
   and `kovan_pipeline_dispatch_refusals_total`; record `queued_at` and refusal
   reasons in `tools/kovan/jobs.py` (`events.log`). *Parallel with Slices 2–3.*
   Slice 1a delivers executor and fix-round duration distributions, rounds per PR, and fix-round totals as retained-batch gauges.
2. **Slice 2 — ARC queue exporter update and GitHub PR-lifecycle textfile
   collector (`yesvus/ops`, `scripts/arc/` + `scripts/kovan/`):**
   Add `arc-ops-<control-plane-host>` (the control-plane host runner), p50/p90 wait, and job
   run duration to `scripts/arc/queue_exporter.py`. Add
   `scripts/kovan/pipeline_github_exporter.py` (with unit tests) to collect CI
   wait (total/queue/run), Titiz review, Orchestrator review, and Owner wait
   for the 24h and 7d rolling windows into `kovan_pipeline_github.prom`.
   *Parallel with Slices 1 and 3.*
3. **Slice 3 — Titiz review-duration histogram (`yesvus/titiz`):**
   Expose `titiz_review_duration_seconds{repo,phase,outcome}` on Titiz's
   existing `/metrics` endpoint from `/data/titiz.db`. Optional for initial
   dashboard launch because Slice 2 already covers end-to-end Stage 4 latency.
   *Parallel with Slices 1–2.*
4. **Slice 4 — Prometheus recording rules, staleness alerts, and Grafana
   dashboard (`yesvus/ops`, `cluster/observability/`):**
   Add the `kovan-pipeline-bottlenecks` PrometheusRule group and
   `kovan-bottlenecks.json` dashboard (plus `kustomization.yaml`,
   `panel-expectations.yaml`, and a link from `kovan.json`). *Depends on
   metric names from Slices 1–2; rollout follows Slice 1–2 deployment.*
