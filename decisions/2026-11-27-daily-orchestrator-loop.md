# Daily orchestrator loop

- Status: accepted, superseded in part by the [check-in operating model](2026-11-27-check-in-operating-model.md), amended by [check-in PR](2026-11-29-check-in-pr.md), amended by [stop the line and selective branch update](2026-11-29-merge-line-and-branch-update.md)
- Tracking: [#2064](https://github.com/yesvus/ops/issues/2064), [#2084](https://github.com/yesvus/ops/issues/2084)

## Context

A weekly sweep and a daily night and morning tick keep the backlog moving, but
otherwise every batch needs a written goal and an Owner approval before it
starts. Asking for that approval on each scheduled tick makes the schedule
depend on the Owner being present. Unattended merges need a risk bound.

## Decision

- Three ticks exist: a weekly sweep, and a daily night and morning tick.
  Ticks run at 02:43 and 07:17 daily and Sunday 15:46 Europe/Istanbul. Each
  tick starts at most 10 new jobs, and at most 8 jobs run at once; a job
  beyond that cap waits until a running job finishes, and jobs still waiting
  when the tick ends are not started. A provider is
  skipped when its five-hour utilization is above 80 %, or when its seven-day
  utilization percent minus the elapsed share of the week (in percent) is above
  15. A provider without a quota metric (OpenCode Go) is bounded only by the
  job caps and stops receiving jobs after it reports a quota or rate-limit
  error.

> Superseded by item 7 of [the Kanban flow decision](2026-12-03-kanban-flow-and-owner-column-limit.md): the shifts and scheduled ticks here are retired and dispatch runs at any hour under the existing gates.

- On the first weekly tick of each month, the loop checks whether a frontier
  model is available for orchestration at about $100 per month from another
  vendor, and records the result on the tracking issue
  ([#2088](https://github.com/yesvus/ops/issues/2088)).
- The orchestrator works in an event chain: each PR event wakes it to review,
  merge and dispatch the next job. The scheduled ticks are a heartbeat
  fallback for that chain, not its primary trigger.
- The standing approval covers the orchestrator loop: the event chain run by
  the single lease holder plus the heartbeat ticks, within the limits in this
  decision. Its written goal is the open `Platform v1` milestone issues, picked
  in the priority order in `AGENTS.md`; its budget is the job caps and quota
  rule here; it stops when no eligible issue remains or every provider is
  skipped. The job caps and the provider quota rule
  above apply to every job start, whether a PR event or a tick triggered it:
  each wake or tick starts at most 10 new jobs, at most 8 jobs run at once
  across the whole loop, and no job starts on a provider the quota rule skips.
- Only one orchestrator acts at a time, enforced by the Kubernetes Lease
  `orchestrator` in namespace `tezgah` ([#2084](https://github.com/yesvus/ops/issues/2084)).
- Unattended merges and live rollouts cover `risk:low`, `risk:medium` and
  `risk:high` PRs, which the orchestrator merges under this decision once the
  PR has a current-head Titiz review, green required CI, resolved review
  threads and a documented rollback (for a change with no live effect,
  reverting the PR is the rollback; otherwise the PR body states it).
  `risk:critical` PRs and their rollouts
  keep explicit Owner approval. A PR that removes or weakens an approval gate,
  a review requirement, a credential boundary, or a backup or restore safeguard
  is `risk:critical`. A rollout that deletes live resources or data, provisions
  credentials or spends money still needs explicit Owner approval of that step,
  whatever the PR's tier.
- Decisions that need the Owner's written answer while the Owner may be away
  get their own issue (or the PR itself) labeled `owner-decision` and assigned
  to the Owner; interactive steering and approvals given in chat stay valid.
- The morning report, with the loop's throughput KPIs, goes in the
  closing window's log file (`docs/journal/<previous window date>.md`); the
  new window's draft check-in PR links to that file; if no window opened for the
  previous plan date, it goes in the log file of the last window that opened.

## Consequences

- Scheduled work proceeds without a per-batch approval, bounded by the standing
  goal, issue selection, budget and stop conditions.
- Every other batch still needs per-batch approval. The standing approval
  covers only the orchestrator loop (event chain plus heartbeat ticks); other
  recurring or self-initiated agent runs remain excluded.
- A lost tick delays work only until the next heartbeat, because the event
  chain normally drives progress.
- Two wakes cannot race on dispatch or merge while the Lease is held.
- The merge gates are amended by
  [stop the line and selective branch update](2026-11-29-merge-line-and-branch-update.md).

Claude (orchestrator), on behalf of @yesvus
