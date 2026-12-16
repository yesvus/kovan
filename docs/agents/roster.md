# Agent roster and routing

Binding for the orchestrator (today the Claude Duet `kovan` channel
coordinator, which reaches the runners through Kule `host_exec` on gurbet): its
routing,
quota and dispatch rules apply to every dispatch. Read it before dispatching. It
lists what can run work, how to call it, which quota it spends and which kind of
task goes where. The [Observed](observed.md) notes are informational; update
them after real runs and keep the file short.

## Subscriptions

Owner estimates of monthly API-equivalent value; they change, so re-check
before relying on them. One account per provider; never open or switch
accounts to get around a limit.

| Subscription | Monthly price | API-equivalent / month | Used for |
| --- | --- | --- | --- |
| Claude Max | $100 | re-check | orchestrator (Claude Code); Haiku, Sonnet and Opus subagents |
| ChatGPT Plus | $20 | ~$191 | codex `gpt-6.2-sol` and `gpt-6-luna` (metered); ChatGPT web (Owner-run; per-model limits, see Runners) |
| Google AI Pro | 190 TRY | ~$230–313 | agy: hydrogen, neon |
| OpenCode Go | $10 | $100 | opencode `deepseek-v4.1-flash`, `mimo-v2.6-flash` |
| Total | $130 + 190 TRY | re-check | |

Codex and Claude grant occasional quota resets; the Owner records them in the
calendar.

## Runners

The external runners (agy, codex, opencode) live in the Tezgah pod
(`kubectl -n tezgah exec -i deploy/tezgah -c opencode -- bash -c '...'`). List
current models with `agy models` and `opencode models`.

| Runner | Invocation | Models (tier) | Quota (onWatch `provider`) |
| --- | --- | --- | --- |
| agy | `agy -p "$PROMPT" --model <m> --dangerously-skip-permissions` | `gemini-4-hydrogen-*` (entry) · `gemini-4-neon-*` (mid, default `gemini-4-neon-medium`) · `gemini-4-carbon-*` (not routed) · `gemini-3.8-flash-*` (not routed) | `antigravity` (`gemini-*`) |
| codex | `codex exec -m <m> --dangerously-bypass-approvals-and-sandbox -C <dir> -o <out> "$PROMPT"` | `gpt-6-luna` (mechanical) · `gpt-6.2-sol` (mid) | `codex` |
| opencode | `opencode run --auto -m <m> "$PROMPT"` | `opencode-go/deepseek-v4.1-flash` (entry, default) · `opencode-go/mimo-v2.6-flash` (entry, on trial) · `opencode-go/claude-haiku-5-5` and `opencode-go/gpt-6-luna` (not routed: small OpenCode Go caps; use the vendor account) | `opencode` |
| Claude Code | main session; Agent tool for subagents | frontier model (orchestrator) · Haiku 5.5 (mechanical), Sonnet 5.5 (mid) and Opus 5.5 (rare top escalation) as subagents | `anthropic` |
| ChatGPT web | owner pastes prompts | — | owner's plan |

Isolation boundary for the bypass flags: the Tezgah pod runs as a non-root
user with no Kubernetes service-account token mounted, and `run-job.sh` passes
the worker a per-job worktree and no GitHub credentials. That boundary is
incomplete: until [#2374](https://github.com/yesvus/ops/issues/2374) is fixed,
the `opencode` container's environment holds the Owner PAT, and workers running
in that container can read it. The pod does hold the runners' own provider
logins, and egress is not restricted, so dispatch only issues whose body and
scope the orchestrator has read.

Until #2374 is fixed, also dispatch no issue whose body or scope carries
untrusted external content (fetched web pages, third-party issue or PR text).

ChatGPT web is human-in-the-loop. Its chat allowance has been separate from the
codex quota, but limits depend on the model, and OpenAI has announced that Plus
allowances will be shared between ChatGPT and Codex (Instant chat excepted), so
re-check before relying on it when codex is low. It needs the Owner present, so
it is never a background lane.
Use it only while the Owner is in the session and executor quotas are low, and
only when the Owner invokes the `chatgpt-batch` workflow in that conversation.
The orchestrator may label candidate issues `chatgpt`; only the Owner starts them.

## Tiers

API list price is the proxy for how much subscription quota a model spends:
subscription metering has tracked API price closely. Prices are USD per
million input/output tokens from secondary sources; re-check before relying
on them.

| Tier | Models (approximate API price in/out) | Work |
| --- | --- | --- |
| Mechanical | `gpt-6-luna` (0.10/0.50) · Claude Haiku 5.5 (0.10/0.50) | Changes whose completeness a named command proves (a grep with zero hits, a test); bulk labels and issue bodies; collecting CI and review threads |
| Entry | `deepseek-v4.1-flash` (0.30/1.20) · `mimo-v2.6-flash` (0.14/0.28) · `gemini-4-hydrogen` (1.50/7.50) | Exact one- or two-file specs: docs, one test, small fixes, review fix rounds |
| Mid | `gpt-6.2-sol` (1–2/5–10) · Claude Sonnet 5.5 (2/10) · `gemini-4-neon` (3/15), then Claude Opus 5.5 (4/20) at the top | Work that needs judgment; Opus is the rare escalation for hard, design or security-sensitive executor work, replacing `gemini-4-carbon`, and is not a default mid executor |
| Frontier | the orchestrator | Design, diagnosis, merge decisions; writes no code |

`gemini-4-carbon` (4/20) is no longer routed.
Decision: [#2254](https://github.com/yesvus/ops/issues/2254).

`gemini-4-hydrogen` has a mid-band list price but is routed in the Entry tier
because its observed draw on the agy quota is low; re-check this if the
antigravity quota drains faster than expected.

The orchestrator manages and decides; it does not write code, and its context is
the scarcest resource. An Opus subagent may execute as the rare top escalation.
Mid models are for work that needs judgment. Mechanical and Entry models take
exact specs.

## Routing

| Task | Executor | Fallback | Escalate to |
| --- | --- | --- | --- |
| Exact spec, one or two files: docs, one test, one-line fix | agy hydrogen (`gemini-4-hydrogen-high`) | opencode `deepseek-v4.1-flash` | `gpt-6-luna`, then `gpt-6.2-sol` |
| Small review fix on a PR branch | agy hydrogen (`gemini-4-hydrogen-high`) | opencode `deepseek-v4.1-flash` | Sonnet subagent |
| UI/UX design or redesign of a page: visual layout, tables, interaction, within existing APIs and data flow | agy hydrogen (`gemini-4-hydrogen-high`) | agy neon (`gemini-4-neon-medium`) | agy neon (`gemini-4-neon-high`, passed explicitly) |
| Bulk mechanical work: labels, issue bodies, collecting CI and review threads | Haiku subagent | opencode `deepseek-v4.1-flash` | — |
| Mechanical multi-file change: rename, search and replace, with a grep-checkable acceptance test | `gpt-6-luna` or Haiku subagent | opencode `deepseek-v4.1-flash` | `gpt-6.2-sol` |
| Web research and source collection | Sonnet subagent | — | — |
| Needs judgment: multi-file design change, CI/validator logic | `gpt-6.2-sol` or agy neon (`gemini-4-neon-medium`; `gemini-4-neon-high` only as an escalation after two failed attempts or when the scope names it) | Sonnet subagent | Opus subagent |
| Hard problem after one failed escalation | Opus subagent (sparingly) | — | orchestrator decides |
| Design, diagnosis, security-sensitive judgment, merge decisions | orchestrator | — | — |
| PR review | Titiz on the PR; plus an Opus final review for `risk:high` and `risk:critical` PRs | — | — |

- agy hydrogen (`gemini-4-hydrogen-high`) is the default Entry executor since
  2026-12-07: the Owner observed better first-pass results than
  `deepseek-v4.1-flash`, which cuts fix rounds, and the agy quota has headroom.
  `deepseek-v4.1-flash` is the fallback when agy is quota-blocked; it shares the
  OpenCode Go quota with Titiz. Use either as an executor with an exact scope,
  never as an orchestrator or for open-ended reasoning.
- Route by how exact the spec is and how many files it touches, not by whether
  it is code. A cheap model on a vague task costs orchestrator context in
  rework.
- Do not spend `gpt-6.2-sol` or neon on work a Mechanical or Entry model can do
  from an exact spec.
- A multi-file change is only mechanical when the scope names a command that
  proves completeness (a grep with zero hits, a test). Executors tend to change
  fewer files than required.
- The agy default model is `gemini-4-neon-medium`, and Kovan's `neon` routing
  entry maps to it; pass `gemini-4-neon-high` explicitly for an escalation.
  `dispatch-job.sh` refuses `gemini-4-carbon`.
- Claude Haiku and Sonnet run as Claude Code subagents on the Claude account.
  Subagents share the access of the session, so give them only work the
  orchestrator may do itself.
- Never select a Claude model through agy; Claude work runs as Claude Code
  subagents.
- Route page design and redesign work to agy: the Owner has observed that
  Gemini models produce stronger UI/UX results. Page design here means
  visual layout and interaction inside a page's existing APIs and data flow;
  a scope that also changes APIs, data flow or several components' behaviour
  follows the "Needs judgment" row, and system design stays with the
  orchestrator. `gemini-4-hydrogen-high` is the executor because page design
  needs little reasoning. Use the fallback `gemini-4-neon-medium` only when
  hydrogen is unavailable or quota-blocked; after one failed hydrogen attempt,
  escalate to `gemini-4-neon-high`.
- `mimo-v2.6-flash` is on trial: give it exact one-file specs and record each
  result in [Observed](observed.md).
- Escalate to the next tier after an executor fails the same job twice, and record the reason on the issue.
- An executor may call `deepseek-v4.1-flash` through opencode as a subagent for
  scouting or mechanical steps: one level deep, and the executor still verifies
  its output.
- Do not dispatch review to a runner or separate session; Titiz reviews PRs
  (`AGENTS.md`). An Owner-invoked ChatGPT review is the Owner's own call.
- The orchestrator verifies every result (diff, tests, bot findings) before
  merge regardless of which runner produced it.
- Work that needs a Claude Doc or interactive back-and-forth with the Owner
  stays in a Duet thread (interactive lane); exact-spec code work goes to the
  runners (executor lane). State lives in the GitHub issue or PR, not only in
  the chat.

## Quota check

Before a batch, query Prometheus (Grafana datasource `prometheus`):

```promql
onwatch_quota_utilization_percent
```

Labels: `provider` and `quota_type`. Codex reports `provider="codex"` with
`quota_type` `seven_day` and `five_hour`; agy reports
`provider="antigravity"` with `quota_type` `gemini-weekly` and `gemini-5h`.
Prefer providers with headroom.
For codex and agy, start a new job while the provider's weekly utilization is
below 95 % and its five-hour utilization is at or below 85 %; otherwise route
the work elsewhere until onWatch shows it reset, except where the banked Codex
reset rule below allows judgment work on `gpt-6.2-sol` above 95 % weekly
([decision](../../decisions/2026-11-28-capacity-quota-and-agy-model.md)).
The Kovan router's `quota_block` in `tools/kovan/routing.py` applies this gate
to codex and agy. It cannot see a banked Codex reset, so the orchestrator
applies that exception when it dispatches.
When `anthropic` five-hour usage is high, the orchestrator delegates more and
does less itself. Do not rotate accounts to get around a provider's limits.

Claude executors (Haiku, Sonnet and Opus subagents) follow the same skip rule
with fixed thresholds: no new Claude executor while `anthropic` five-hour
utilization is at or above 60 % or seven-day at or above 80 %. The orchestrator
is exempt. Executors never run on Fable; the `seven_day_scoped_fable` quota is
kept for the orchestrator.

OpenCode Go reports `provider="opencode"` with `quota_type` `five_hour`,
`weekly` and `monthly`. Start a new opencode job while weekly and monthly
utilization are below 95 % and five-hour utilization is at or below 85 %; Titiz
shares this quota, so tell the Owner when monthly passes 90 %.

The orchestrator may use a banked Codex reset when the weekly quota is exhausted
and the natural reset is more than a day away, or when a reset is close to expiry.
Use the CLI when it supports this action. Do not automate the ChatGPT web UI.
The Codex CLI has no reset command, so ask the Owner to press it until a CLI
path exists.
A reset close to expiry is used rather than lost: ahead of an expiry, route
work that needs judgment to `gpt-6.2-sol` first, never easy work.

While a banked Codex reset exists, a near-exhausted Codex weekly quota, meaning
weekly utilization at or above 95 %, is not a reason to route work elsewhere:
work that needs judgment keeps going to `gpt-6.2-sol` above 95 % weekly until the
weekly quota is exhausted (100 %).
The five-hour quota rule is unchanged. Once the weekly quota is exhausted, route
Codex work elsewhere, apply the reset conditions above, and resume Codex
after the reset. Check the calendar for banked resets before a batch. Without a
banked reset, a weekly quota at or above 95 % routes work elsewhere as stated
earlier in this section.

Decision records: [agent economics and dispatch](../../decisions/2026-11-27-agent-economics-and-dispatch.md)
for routing, and
[the check-in operating model](../../decisions/2026-11-27-check-in-operating-model.md)
for the reset permission.

## Dispatch

Under the [Agent GitHub identities decision](../../decisions/2026-11-29-agent-github-identities.md),
the orchestrator switch took effect on 2026-12-01: orchestrator GitHub writes
go out as `yesvus-orchestrator` through `gh-orchestrator`. The dispatcher
(push and PR creation) still writes as the Owner until `yesvus-executor`
passes its activation checks, and the `opencode` container's environment holds
that Owner PAT, which workers running in it can read
([#2374](https://github.com/yesvus/ops/issues/2374)).

For a manual dispatch or a scheduled tick in an approved batch, check the
issue status before queueing it. Skip issues in **In review**, issues with an
open PR, and issues in **In progress** or with the legacy `in-progress` claim
label unless the latest claim comment belongs to the current batch. Set each
selected issue to **Todo** when queueing it, except an issue already in
**In progress**, which keeps that status so the dispatcher resumes it through
the claim check. If the status cannot be read, do not queue the issue; the
dispatcher would stop without claiming it. An issue in another repository that
is not on the project has no status to read: queue it when it has no legacy
`in-progress` label and no open PR (see
[tools/kovan/README.md](../../tools/kovan/README.md)). An issue that has no
status at all is not a read failure: it is queued like **Todo**, and the legacy
`in-progress` label check still applies. If setting **Todo** fails, log the
failure and continue.

Copy [run-job.sh](../../tools/kovan/run-job.sh),
[dispatch-job.sh](../../tools/kovan/dispatch-job.sh), [repository.sh](../../tools/kovan/repository.sh), and
[sweep-tmp.sh](../../tools/kovan/sweep-tmp.sh) together into the Tezgah
batch directory (`/workspace/jobs/day-<date>/`). Run the dispatcher from that
directory. `dispatch-job.sh` runs `sweep-tmp.sh` automatically before each
launch when the script is present and executable; it is best-effort and always
lets the dispatch continue. It removes top-level entries under `/tmp` (override
with `KOVAN_SWEEP_ROOT`) older than `KOVAN_SWEEP_DAYS` days (default 2) that no
visible process uses, and keeps `opencode-runtime`, `tezgah-*` runtime files,
sockets, directories containing sockets, and the batch directory.

```sh
./dispatch-job.sh <id> <issue> <runner> <model> [--repo yesvus/titiz] < scope.md
```

The default repository is `yesvus/ops`. Non-ops jobs require a matching checkout under `/workspace`.
Or run the checkout copy from the checkout root, with `KOVAN_BATCH_DIR` set to
the batch directory. `KOVAN_BATCH_DIR` selects the batch directory only; it does
not change the script path:

```sh
KOVAN_BATCH_DIR=<batch dir> ./tools/kovan/dispatch-job.sh <id> <issue> <runner> <model> [--repo yesvus/titiz] < scope.md
```

Run the runner liveness check in the kovan-orchestrate skill from the batch
directory in either case; it matches the runner's batch directory, not its
working directory.

It sets the issue to **In progress** or adds the legacy claim label if the
status write fails. It stops if both writes fail. After posting a claim comment,
it creates a `day/<issue>-<date>` worktree from the selected checkout’s `origin/HEAD` and runs the worker
with no GitHub credentials, then pushes and opens a PR from `summary.md`,
ready for review. A batch needs the Owner-approved goal, issue list, quota
budget and stop conditions that `AGENTS.md` requires (the orchestrator loop
may dispatch only during the window in
[the check-in operating model](../../decisions/2026-11-27-check-in-operating-model.md));
no batch PR is merged before the orchestrator reviews it and the Owner
approves, except `risk:low`, `risk:medium` and `risk:high` PRs, which the
orchestrator merges subject to
the check-in operating model and the merge gates in
[the daily orchestrator loop](../../decisions/2026-11-27-daily-orchestrator-loop.md);
`risk:critical` keeps explicit Owner approval. Dependency-update PRs (Renovate,
Dependabot) need no Owner question and follow the normal risk tiers; a `risk:critical` one
keeps explicit Owner approval of its exact head
([Owner working rules](../../decisions/2026-11-30-owner-working-rules.md)). `risk:critical`
covers only changes that take effect live on credentials, secrets, production
data, approval or review enforcement, or backup and restore of production data, or that can cause severe production disruption (for example scaling a production workload to zero or removing a production Service) or that widen external exposure or authorization (for example a public Ingress host, removing authentication middleware, or a broader RBAC or Kule role), where those two criteria apply to changes that take effect live (at merge, for example through Argo CD auto-sync, or at rollout), not to inert code that would have such an effect only when activated, whose first activation is the Owner's;
docs-only governance changes and inert code are `risk:high` at most, unless they remove or weaken an approval gate,
a review requirement, a credential boundary or a backup/restore safeguard
([decision](../../decisions/2026-11-30-security-findings-and-risk-tiers.md)).
Changes to rule files (`CLAUDE.md`, `AGENTS.md`, this roster, `decisions/`, `.claude/skills/`, the PR risk policy and the binding documents in `AGENTS.md`) are merged by the Owner at any tier ([rule 4](../../decisions/2026-11-30-security-findings-and-risk-tiers.md)).
Per-job scope goes in `<id>/scope.md`; progress is appended to `events.log`.
After opening the PR, the dispatcher sets the issue to **In review**.
If that PR is closed unmerged, reset the issue to **Todo** by hand; the
dispatcher skips issues in **In review**.
Failures post a redacted log excerpt on the issue. Clean stops without a commit
post the worker summary. Both normally restore the prior status or **Todo**
and remove any owned claim label, even if the status restore fails.
The claim belongs to the batch. The dispatcher checks the latest claim comment
before resuming an issue marked **In progress** or carrying the legacy label.
A setup collision with an existing job id or branch preserves the claim. Retry
with a new job id and a branch suffix.
Each finished job appends one record to the batch directory’s `outcomes.jsonl`.

Limits: see [the daily orchestrator loop](../../decisions/2026-11-27-daily-orchestrator-loop.md).
The identity of the orchestrator and executors follows
[vendor-neutral orchestration](../../decisions/2026-11-27-vendor-neutral-orchestration.md).

## Observed

After each job lands or is abandoned, add one line to [observed.md](observed.md)
in the format described there. That file is not loaded into sessions; read it
when revising the routing table.
