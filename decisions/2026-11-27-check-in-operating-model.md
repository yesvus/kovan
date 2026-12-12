# Check-in operating model

Superseded in part by [2026-12-03 kanban flow](2026-12-03-kanban-flow-and-owner-column-limit.md): the check-in PR and the window are retired.

- Status: accepted, amended by [day and night shifts](2026-11-28-day-and-night-shifts.md), [check-in PR](2026-11-29-check-in-pr.md), [standing scope, Owner live gate and dispatch window](2026-11-30-owner-scope-gates-and-window.md) and [Owner working rules](2026-11-30-owner-working-rules.md)
- Tracking: [#2084](https://github.com/yesvus/ops/issues/2084), [#2157](https://github.com/yesvus/ops/issues/2157), [#2186](https://github.com/yesvus/ops/issues/2186)

## Context

Agents cannot reliably run an open-ended loop at their current level. The
Owner sets motivation, budget and priorities. The daily check-in is the
control point.

## Decision

- The morning task runs at 07:47 Europe/Istanbul and prepares the report by
  08:00. It opens a draft check-in PR containing only that window's plan file,
  `docs/check-ins/YYYY-MM-DD.md`. The window opens at the later of 08:00
  Europe/Istanbul and the Owner's merge of that window's check-in PR, and
  closes at 08:00 Europe/Istanbul the next day. Plan and log files are named
  for the plan date, the date of the latest 08:00 Europe/Istanbul
  at or before the window's start. During the window, the Owner changes
  direction by merging an amendment PR to the plan file.
- During the window, the event chain and the Lease-holding session's one-shot check-ins work through the listed
  items first, then open `Platform v1` milestone issues in the
  [AGENTS.md priority order](../AGENTS.md#platform-v1-priority-2026-11-23),
  alongside non-production Birted milestone work (not Birted production,
  databases, secrets, legal matters or go/no-go), then backlog, within the
  existing job caps and provider quota rule.
  [Day and night shifts](2026-11-28-day-and-night-shifts.md) narrows this at
  night: from 17:00 to 08:00 the orchestrator dispatches only `risk:low` and
  `risk:medium` work on its own. The
  [morning pause](2026-11-30-owner-scope-gates-and-window.md) ends that night
  dispatch earlier when the check-in PR is opened before 08:00.

> Superseded by item 7 of [the Kanban flow decision](2026-12-03-kanban-flow-and-owner-column-limit.md): the shifts are retired and dispatch runs at any hour under the existing gates.

- Once the check-in PR is opened, pause new job dispatch until the Owner
  merges it and the next window opens. The pause gives the Owner time to
  review and discuss the plan. An explicit Owner request in the conversation
  overrides the pause (rule 4 of the
  [standing scope decision](2026-11-30-owner-scope-gates-and-window.md)).
- Outside the window, standing job dispatch is paused. The orchestrator may
  still open PRs and issues and run fix rounds on open PRs.
  It may dispatch work the Owner explicitly requests in that conversation.
  Running jobs finish and their PRs follow the applicable merge rules.
  The morning report continues.
- Inside the window the orchestrator keeps the job capacity in use. While a
  job slot is free and an item in the work order above can be scoped, it
  dispatches the next one in that order; reviews and conversation with the
  Owner do not pause dispatch. The morning pause applies once the check-in
  PR is opened. Limits in this record or in the provisions it
  keeps in force (the job caps, the provider quota rule and the stop after two
  consecutive job failures) hold dispatch back as a whole. A missing Owner
  decision or a file conflict holds back only the item concerned, and the next
  item in the order is dispatched instead; a job that would change files an
  earlier running job is changing waits for that job to finish. Each report
  states how many of the job slots allowed by the cap were in use (peak
  concurrent jobs in the window, next to the number of jobs run) and, when
  slots stayed idle, why.
- The orchestrator may merge `risk:low` and `risk:medium` PRs at any time once
  they pass every existing gate. Only the Owner merges PRs touching
  `docs/check-ins/`. Outside the window the Lease-holding session runs a merge pass and may run fix rounds on open PRs and work the Owner explicitly requests in the conversation; it starts no standing job dispatch.
  The orchestrator may merge `risk:high` PRs only inside the window after its
  deep review and all existing gates pass. The unattended night shift may merge
  only `risk:low` and `risk:medium` PRs, inside the window as well.
  [Day and night shifts](2026-11-28-day-and-night-shifts.md) narrows this:
  `risk:high` PRs merge only in the day shift (08:00 to 17:00
  Europe/Istanbul), and at night a merge that Argo CD deploys to production
  automatically waits for the day shift, whatever its risk tier.

> Superseded by item 7 of [the Kanban flow decision](2026-12-03-kanban-flow-and-owner-column-limit.md): `risk:high` merges, merges to Argo CD auto-sync production paths and live rollouts run only from 08:00 to 22:00 Europe/Istanbul; other merges run at any hour.

- The weekly PR sweep sorts and reports only.
- The orchestrator may use a banked Codex reset through a CLI path when the
  Codex weekly quota is exhausted and the natural reset is more than a day
  away, or when a reset is close to expiry. It never automates the ChatGPT web
  UI. While no CLI path exists, it asks the Owner to press the reset.

## Consequences

This replaces the open-ended standing approval, morning tick schedule and
duties, weekly sweep duties and unattended merge scope in
[the daily orchestrator loop](2026-11-27-daily-orchestrator-loop.md).
All other provisions remain in force, including the job caps, provider quota
rule, single-orchestrator Lease, merge gates, explicit Owner approval for
`risk:critical` PRs and rollouts, and Owner-gated rollout steps.

This also replaces the Owner-only reset rule in
[agent economics and dispatch](2026-11-27-agent-economics-and-dispatch.md)
(item 5 and the closing note that pressing a reset stays Owner-only). The
routing rules in that record are unchanged.

Claude (orchestrator), on behalf of @yesvus
