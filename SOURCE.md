# Source

The paths below were copied from `yesvus/ops` at commit
`1d162dc61f3712216820181df494fd73a1015f6a`. See the local divergences below.

`yesvus/ops` stays the source of truth until cutover. When `tools/kovan/`
changes in ops before cutover, re-sync the copied paths and update this file.

## Copied paths (102)

- `decisions/2026-11-27-agent-economics-and-dispatch.md`
- `decisions/2026-11-27-check-in-operating-model.md`
- `decisions/2026-11-27-daily-orchestrator-loop.md`
- `decisions/2026-11-27-vendor-neutral-orchestration.md`
- `decisions/2026-11-28-day-and-night-shifts.md`
- `decisions/2026-11-30-security-findings-and-risk-tiers.md`
- `docs/agents/roster.md`
- `docs/kovan-stats/README.md`
- `docs/kovan/bottleneck-metrics.md`
- `docs/rfcs/0019-kovan-agent-orchestration.md`
- `plans/kovan-mcp/tezgah-deployment-patch.yaml`
- `scripts/ci/pr_risk_floor.py`
- `tests/fixtures/board_reconcile/snapshot.json`
- `tests/fixtures/kovan_stats/events.log`
- `tests/fixtures/kovan_stats/github-data.json`
- `tests/fixtures/kovan_stats/merged-prs.txt`
- `tests/fixtures/kovan_stats/outcomes.jsonl`
- `tests/fixtures/kovan_stats/quota-samples.json`
- `tests/fixtures/kovan_stats/rounds.jsonl`
- `tests/test_kovan_board_reconcile.py`
- `tests/test_kovan_board_token.py`
- `tests/test_kovan_capacity.py`
- `tests/test_kovan_dispatch_job.py`
- `tests/test_kovan_draft_pr.py`
- `tests/test_kovan_eta.py`
- `tests/test_kovan_github_broker.py`
- `tests/test_kovan_job_usage.py`
- `tests/test_kovan_jobs.py`
- `tests/test_kovan_metrics.py`
- `tests/test_kovan_metrics_pipeline.py`
- `tests/test_kovan_notify_inbox.py`
- `tests/test_kovan_notify_owner.py`
- `tests/test_kovan_openhands_skip.py`
- `tests/test_kovan_prefetch.py`
- `tests/test_kovan_prereview.py`
- `tests/test_kovan_push_destination.py`
- `tests/test_kovan_push_guard.py`
- `tests/test_kovan_record_subagent.py`
- `tests/test_kovan_repositories.py`
- `tests/test_kovan_routing.py`
- `tests/test_kovan_run_accounting.py`
- `tests/test_kovan_run_accounting_shell.py`
- `tests/test_kovan_run_fix.py`
- `tests/test_kovan_run_fix_broker.py`
- `tests/test_kovan_run_fix_fetch.py`
- `tests/test_kovan_run_fix_inbox.py`
- `tests/test_kovan_run_fix_outcome_text.py`
- `tests/test_kovan_run_job.py`
- `tests/test_kovan_run_job_area_labels.py`
- `tests/test_kovan_run_job_base.py`
- `tests/test_kovan_run_job_broker.py`
- `tests/test_kovan_run_job_outcome_text.py`
- `tests/test_kovan_run_job_pr.py`
- `tests/test_kovan_run_job_risk_floor.py`
- `tests/test_kovan_run_job_setup.py`
- `tests/test_kovan_run_job_suffix.py`
- `tests/test_kovan_run_job_triage.py`
- `tests/test_kovan_run_job_usage.py`
- `tests/test_kovan_server.py`
- `tests/test_kovan_stalls.py`
- `tests/test_kovan_stats.py`
- `tests/test_kovan_status_drift.py`
- `tests/test_kovan_sweep_tmp.py`
- `tests/test_kovan_sweep_worktrees.py`
- `tests/test_kovan_tiers.py`
- `tests/test_kovan_wait.py`
- `tests/test_pr_risk_floor.py`
- `tools/kovan/README.md`
- `tools/kovan/__init__.py`
- `tools/kovan/accounting.sh`
- `tools/kovan/board-reconcile.py`
- `tools/kovan/board.sh`
- `tools/kovan/capacity.py`
- `tools/kovan/dispatch-job.sh`
- `tools/kovan/eta.py`
- `tools/kovan/fetch-pr-timeline.sh`
- `tools/kovan/gates.py`
- `tools/kovan/github_broker.py`
- `tools/kovan/human-merge-paths.txt`
- `tools/kovan/job_usage.py`
- `tools/kovan/jobs.py`
- `tools/kovan/kgh`
- `tools/kovan/metrics.py`
- `tools/kovan/notify-inbox.sh`
- `tools/kovan/notify-owner.sh`
- `tools/kovan/pre-pr-review.md`
- `tools/kovan/prereview.sh`
- `tools/kovan/record_subagent.py`
- `tools/kovan/repository.sh`
- `tools/kovan/requirements.txt`
- `tools/kovan/routing.json`
- `tools/kovan/routing.py`
- `tools/kovan/run-fix.sh`
- `tools/kovan/run-job.sh`
- `tools/kovan/run_accounting.py`
- `tools/kovan/server.py`
- `tools/kovan/stalls.py`
- `tools/kovan/stats.py`
- `tools/kovan/status-drift.sh`
- `tools/kovan/sweep-tmp.sh`
- `tools/kovan/sweep-worktrees.sh`
- `tools/kovan/tiers.py`

## Local divergences from yesvus/ops

- `tools/kovan/notify-owner.sh` requires `ALERTMANAGER_URL` for delivery.
  `tests/test_kovan_notify_owner.py` covers the missing URL.
- The metrics docs use placeholders for the node exporter textfile directory
  and the in-cluster metrics endpoint.
- The deployment patch is a test fixture with placeholder image, paths,
  secret names and in-cluster metrics endpoint. Live deployment configuration
  is maintained outside this repository.
- Only the Routing section of `docs/agents/roster.md` was synced.
- Real host names replaced with role descriptions.
- `decisions/` and `docs/` are a partial sync; links to decisions or docs that are not copied point into the private ops repository.
- Runner placeholders: `arc-ops-<worker-host>` and `arc-ops-<control-plane-host>`.
- Internal hostnames replaced with descriptions.
