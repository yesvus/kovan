# Kovan window summaries

Generate window statistics and Prometheus text exposition metrics from a Kovan
batch directory:

```bash
tools/kovan/fetch-pr-timeline.sh --out pr-timeline.json 1234 1235
python3 tools/kovan/stats.py BATCH_DIR \
  --window YYYY-MM-DD \
  --github-data pr-timeline.json \
  --prom-out /path/to/kovan_window.prom
```

Optional `--summary-dir DIR` writes a deterministic JSON summary named
`YYYY-MM-DD.json` atomically. Both `--summary-dir` and `--prom-out` replace the
target file atomically; the same inputs produce identical bytes. `stats.py`
makes no network calls.

## Metrics and Grafana

`--prom-out FILE` writes `kovan_window_*` gauges in Prometheus text exposition
format (labels `window`, `shift`, `runner`, `model`, `outcome`, `phase`; no PR,
issue, or job ID labels) suitable for the host `node_exporter` textfile
collector (for example `/home/yesvus/srv/observability/textfile/kovan_window.prom`
on the CI node).

The companion Grafana dashboard lives at
`cluster/observability/grafana-dashboards/dashboards/kovan-lead-time.json`
(lead-time phases stacked, median/p90 by phase, concurrency against the cap of
8, and jobs by runner, model, and outcome).

## Summary fields

| Field | Type | Meaning |
| --- | --- | --- |
| `schema_version` | integer | Summary schema version, currently 1. |
| `generated_from` | object | Input file names, relative to the batch directory. |
| `generated_from.outcomes` | string | Job outcome file, `outcomes.jsonl`. |
| `generated_from.events` | string | Job and fix-round event file, `events.log`. |
| `window` | string | Window start date in `YYYY-MM-DD` format. |
| `timezone` | string | IANA time zone, `Europe/Istanbul`. |
| `shifts` | object | Named period buckets for the two shifts and the full window. |
| `shifts.day` | period bucket | 08:00 to 17:00 local time. |
| `shifts.night` | period bucket | 17:00 to 08:00 the following day. |
| `shifts.window` | period bucket | 08:00 to 08:00 the following day. |
| `hours` | array of period buckets | One bucket per hour, ordered by start time. |
| `undated_unparsed_lines` | integer | Unparsed input lines without a usable timestamp. |

## Period bucket fields

| Field | Type | Meaning |
| --- | --- | --- |
| `start` | string | Inclusive local start, as an ISO 8601 timestamp with offset. |
| `end` | string | Exclusive local end, as an ISO 8601 timestamp with offset. |
| `jobs_started` | integer | Jobs that started in the period. |
| `jobs_by_runner_model` | array of objects | Jobs that started in the period, grouped by runner and model. |
| `jobs_by_runner_model[].runner` | string | Runner name. |
| `jobs_by_runner_model[].model` | string | Model name. |
| `jobs_by_runner_model[].jobs_started` | integer | Job starts for this runner and model. |
| `jobs_by_runner_model[].outcomes` | object mapping strings to integers | Counts by recorded outcome. Jobs without recorded outcomes add no entry. |
| `job_wall_time_seconds` | object | Durations for completed jobs that started in the period. |
| `job_wall_time_seconds.median` | number or null | Median duration in seconds. |
| `job_wall_time_seconds.p90` | number or null | Nearest-rank 90th percentile duration in seconds. |
| `fix_rounds_started` | integer | Fix rounds that started in the period. |
| `fix_rounds_by_runner_model` | array of objects | Fix rounds that started in the period, grouped by runner and model. |
| `fix_rounds_by_runner_model[].runner` | string | Runner name. |
| `fix_rounds_by_runner_model[].model` | string | Model name. |
| `fix_rounds_by_runner_model[].rounds_started` | integer | Fix-round starts for this runner and model. |
| `fix_rounds_by_runner_model[].median_duration_seconds` | number or null | Median duration in seconds for completed rounds in the group. |
| `concurrency` | object | Simultaneous jobs and fix rounds overlapping the period, clipped to its boundaries. Unfinished runs are capped at 1 hour from start (or the latest observed event, whichever is earlier). |
| `concurrency.peak` | integer | Maximum concurrent runs. |
| `concurrency.average` | number | Total overlap in run-seconds divided by the period length in seconds. |
| `unparsed_lines` | integer | Unparsed lines timestamped in the period. The full-window bucket also includes undated lines. |

## Lead-time fields (when `--github-data` is supplied)

| Field | Type | Meaning |
| --- | --- | --- |
| `lead_time.by_pr` | array of objects | Per-PR lead-time breakdown (`pr`, `job`, `runner`, `model`, `shift`, `fix_round_count`, `phases`). |
| `lead_time.summary` | object | Aggregated `count`, `median`, `p90`, and `sum` (seconds) across the window for each phase: `queue`, `executor_run`, `ci_wait`, `independent_review_wait`, `orchestrator_review_wait`, `fix_rounds`, `owner_wait`, `total`. |
| `lead_time.by_shift` | object | Same phase aggregation split into `day`, `night`, and `window`. |

Job median and p90 are `null` when the period has no completed job durations,
including periods with no job starts. A fix group's median is `null` when the
group has no completed round durations.

Within a schema version, changes may only add fields. Renaming or removing a
field, or changing its type or meaning, requires a `schema_version` bump.
