# Day and night shifts inside the check-in window

Superseded in part by [2026-12-03 kanban flow](2026-12-03-kanban-flow-and-owner-column-limit.md): the day and night shifts are retired.

- Status: accepted, amended by [check-in PR](2026-11-29-check-in-pr.md) and [Owner working rules](2026-11-30-owner-working-rules.md)
- Tracking: [#2273](https://github.com/yesvus/ops/issues/2273)

## Context

The [check-in operating model](2026-11-27-check-in-operating-model.md) has one
24-hour window with the same rules throughout. The Owner is reachable during the
day and not at night, but the record does not distinguish them: the event chain
may merge `risk:high` PRs at any hour inside the window, and nothing tells the
Owner what the day produced before the night begins.

## Decision

- The window has two shifts. No second check-in is required: the window opens
  at the later of 08:00 Europe/Istanbul and the Owner's merge of that window's
  check-in PR, and closes at 08:00 Europe/Istanbul the next day.
- Day shift, 08:00 to 17:00 Europe/Istanbul: the current rules. `risk:high`
  merges, Owner-gated rollout steps and work that may need the Owner belong
  here.
- Night shift, 17:00 to 08:00: the orchestrator dispatches and merges only
  `risk:low` and `risk:medium` on its own; `risk:high` waits for the day shift,
  and there is no live rollout, by the event chain as well as the one-shot check-ins. A
  `risk:critical` PR may still be merged at night once the Owner has explicitly
  approved its exact head, because that approval is the gate. Items that need
  the Owner get the `owner-decision` label and are assigned to the Owner.
- At night, a merge that Argo CD deploys to production automatically (a change
  under a path an auto-synced production Application tracks, per
  [ADR 007](007-production-auto-sync.md)) counts as a live rollout and waits
  for the day shift, whatever its risk tier.
- The orchestrator merges the 17:00 handover as an update to
  `docs/journal/YYYY-MM-DD.md` of the current window or, when no window is
  open, of the last window that opened, under the normal gates. It records
  jobs run, slots used, open PRs by risk and the Owner queue, and may include a
  proposed night focus for information. If the Owner has merged no plan
  amendment between 17:00 and 18:00, the night shift continues the morning
  plan under the night rules. The Lease holder prepares the update at 17:00
  when awake. Otherwise, the next session that holds the Lease and is awake after
  17:00 (the same holder on its next wake, or a session that takes the Lease) posts
  the missed update before it dispatches or merges any more work.
- A `risk:high` PR that becomes mergeable after 17:00 waits for the next day
  shift.
- `risk:critical` is unchanged: it needs explicit Owner approval of the exact
  head.

## Consequences

The check-in operating model is amended in its merge and dispatch rules; all
its other provisions remain in force, including the job caps, provider quota
rule, single-orchestrator Lease, merge gates and Owner-gated rollout steps. The
night shift only narrows what may be dispatched, merged and rolled out.

> Superseded by item 7 of [the Kanban flow decision](2026-12-03-kanban-flow-and-owner-column-limit.md): the shifts are retired and dispatch runs at any hour under the existing gates; `risk:high` merges, merges to Argo CD auto-sync production paths and live rollouts run only from 08:00 to 22:00 Europe/Istanbul.

Claude (orchestrator), on behalf of @yesvus
