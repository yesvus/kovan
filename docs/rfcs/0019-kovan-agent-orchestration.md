# RFC 0019: Kovan agent orchestration, quota and dispatch

Status: Draft

Related issue: [#2053](https://github.com/yesvus/ops/issues/2053)

## Problem

Routing, quota, dispatch, events and review already have their own tools and
rules. They need one name and a clear boundary inside `yesvus/ops`.

## Options

Use Kovan as the name for those existing parts. A separate framework, queue
or Hatchet dependency would add a second execution path for the same work.

## Decision

Resume using the Kovan name inside `yesvus/ops`. Kovan was parked after an
executor-class model took the orchestration role. The
[postmortem, follow-up 4](../postmortems/2026-11-19-agent-sprawl-and-hygiene.md#follow-ups)
calls for separating decision-making and execution by model class. The freeze
on autonomous batch starts remains in effect.

### 1. Definition and boundary

| Part | Existing mechanism and gaps |
| --- | --- |
| Roster and routing | The [agent roster](../agents/roster.md) is the dispatch reference for runner, model and escalation choices. |
| Quota telemetry | Use OnWatch’s `onwatch_quota_utilization_percent` series in Prometheus for routing. [#2040](https://github.com/yesvus/ops/issues/2040) tracks the OpenCode Go quota gap. |
| Dispatch | `run-job.sh` in the Tezgah pod runs scoped jobs in per-job worktrees. Workers have no GitHub credentials. The batch wrapper handles GitHub publication outside the worker. |
| Events | Kanca provides [GitHub PR subscriptions](../../images/kanca/server.py). [#2045](https://github.com/yesvus/ops/issues/2045) tracks job completion and failure events. [#2046](https://github.com/yesvus/ops/issues/2046) tracks routing alert and quota events to issues. |
| Review | Titiz reviews the PR. The orchestrator verifies the current diff, tests and review findings before merge. |

GitOps deployment, infrastructure administration, credential vending,
production monitoring and incident response remain under their own policies.
The boundary includes quota telemetry for dispatch. Request-level usage and
cost accounting remain under Agent Economics.

### 2. Invariants

- The Claude Code main session is the frontier-model orchestrator. Executor
  models never orchestrate.
- Use one account per provider. Never rotate accounts to bypass quotas.
- Executors receive no GitHub credentials. The runners' provider logins stay
  within the existing Tezgah boundary.
- Merge requires orchestrator verification and explicit Owner approval, alongside
  required CI and current-head review.
- Use events for orchestration feedback. No polling timers or recurring agent
  runs. Events can inform an approved job or batch. They grant no authority to
  start another one.
- ChatGPT web is available only when the Owner invokes it in the conversation.
  It has no background lane.

### 3. Relationship to earlier documents

| Document | Relationship |
| --- | --- |
| [Agent organization access](../../decisions/2026-11-16-agent-organization-access.md) | Supersedes the restriction on using the Kovan name inside Ops. Its rejection of a custom framework remains. |
| [Agent organization model](../../decisions/2026-11-18-agent-organization-model.md) | Narrows Kovan from a prospective task/run-state system to the boundary for existing Ops components. The standing hierarchy remains historical. |
| [Internal-first Agent Economics](../../decisions/2026-11-20-internal-first-agent-economics.md) | Unchanged. The historical upstream snapshot stays frozen and its feedback policy stays retired. |
| [OpenCode CoS and steward](../../decisions/2026-11-20-opencode-cos-steward.md) | Unchanged as history. The standing dispatch path remains retired. |
| [On-demand agent work](../../decisions/2026-11-22-on-demand-agent-work.md), [AGENTS.md](../../AGENTS.md) and [CLAUDE.md](../../CLAUDE.md) | Unchanged. Preserve Owner-gated work, the freeze and frontier orchestration. The frozen Kovan reference is the historical upstream repository. |
| [RFC 0004](https://github.com/yesvus/ops/blob/0992c91a44065fff0cd2d0502f8a92cbbc484fe3/docs/rfcs/0004-orchestrator-seats-on-openhands.md) | Supersedes the historical proposal to use Kovan for `.kovan` role files, persistent seats and polling. The RFC remains superseded. |
| [RFC 0005](https://github.com/yesvus/ops/blob/0992c91a44065fff0cd2d0502f8a92cbbc484fe3/docs/rfcs/0005-subagent-execution-across-harnesses.md) | Unchanged. The OpenCode Lead hierarchy remains superseded and its Kovan links remain historical. |
| [RFC 0016](0016-owner-gated-on-demand-agent-execution.md) | Narrows the execution design for Kovan to scoped Tezgah jobs. The ARC pilot remains a proposal, the autonomous-dispatch freeze stays in force and no export or snapshot is needed. |
| [RFC 0017](0017-onwatch-independent-lifecycle.md) | Unchanged. OnWatch deployment and scrape verification remain separate. |
| [Agent runtime charter](https://github.com/yesvus/ops/blob/0992c91a44065fff0cd2d0502f8a92cbbc484fe3/docs/leads/agent-runtime.md) and [historical triage](https://github.com/yesvus/ops/blob/0992c91a44065fff0cd2d0502f8a92cbbc484fe3/docs/leads/history/triage-2026-11-16.md) | Unchanged. Preserve history and leave old role contracts and bootstrap entrypoints retired. |
| [Hatchet ACP experiment](../../experiments/hatchet/ACP_CONTRACT.md) | Unchanged. The pilot remains an experiment outside Kovan. |
| [ARC pilot](../../cluster/arc-pilot/README.md), [repository retirement](../../cluster/arc-pilot/repositories/README.md) and [runner scaffolding](../ci/runner-scaffolding.md) | Unchanged. Archived repositories, retired runner lanes and old bootstrap instructions remain historical. |
| [Argo CD projects](../../cluster/projects/README.md) and [agent access](../../hosts/gurbet/k3s/agent-access/README.md) | Unchanged. Threat-model references grant no new access. |
| [Resource budget](../../hosts/jelly/RESOURCE_BUDGET.md) and [inventory](../../inventory.md) | Unchanged as historical infrastructure records. Archived runner capacity and an old sync observation do not establish current orchestration. |
| [GitHub App issuer plan](../../plans/github-app-issuer/README.md) | Unchanged. Executors still have no GitHub identity. |
| [Optio retirement](../../runbooks/optio.md) | Narrows the referenced Kovan direction to the Ops components above. Optio remains retired. |
| [ARC queue exporter test](../../scripts/arc/test_queue_exporter.py) and [Argo registration ledger](../../scripts/argocd-registration-identities.json) | Unchanged. Keep the retired lane excluded and preserve its recorded registration identity. |

## Implementation

### 4. Dashboard

Use one Grafana dashboard for Kovan. Later expose it at `kovan.int.yesvus.com`
using the existing private ingress and SSO pattern. Use Grafana for the UI.

- Quota utilization by provider and window, with a reset calendar note.
- Jobs by runner and model.
- Outcomes of merged, no commit and failed.
- Rework dispatches per job and job duration.

First, `run-job.sh` must publish job outcome metrics under #2045. Report the
eventual merge from the PR lifecycle, since worker completion precedes review.
Keep per-job correlation in existing job or PR records and export bounded
aggregates to Prometheus without job, session, issue or PR IDs as labels.
Use the measured results in place of the hand-written roster “Observed” lines.

### 5. Phases

1. Deliver job completion and failure events with job metrics in #2045 and the
   OpenCode Go quota metric in #2040.
2. Check the dashboard JSON into Git and configure the private hostname.
3. Route alert and quota events to issues in #2046.

Track each phase separately and review its changes in separate PRs. This RFC
contains no rollout changes.

### 6. Non-goals and open questions

A repository split, a workflow engine or queue (including Hatchet), and
autonomous batch starts without Owner approval are out of scope. Phase 1
must establish how final PR outcomes and rework are correlated with job
records for dashboard reporting.

## Success criteria

- The roster, telemetry, dispatch, event and review boundaries are explicit.
- Dashboard rollout follows verified job metrics and OpenCode Go quota data.
- Event delivery supports existing approvals and never starts unapproved work.
