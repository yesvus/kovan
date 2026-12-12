# Security findings, risk tiers and orchestrator conduct at startup pace

- Status: accepted
- Tracking: none (Owner decision in chat)

## Context

This is a one-developer project working at startup pace. Review and approval
gates were stopping progress on minor security and credential details. The
services sit inside a tailnet behind Authentik and OpenBao. That perimeter does
not cover agents already inside it that read untrusted text (issue bodies,
review comments, bot output), so a short list of hard stops stays.

## Decision

Approved by @yesvus in chat, 2026-11-30.

1. **Hard stops.** These are the only security findings that stop a PR or a
   task and go to the Owner:
   1. a secret value exposed in chat, logs, a commit or a PR;
   2. an agent or worker gaining host root, Kule `host_exec` beyond its granted role,
      or the Owner's credentials;
   3. irreversible deletion or corruption of production data;
   4. a live change to credentials or secrets (minting, rotation, policy
      writes), which keeps explicit Owner approval.
2. **Everything else goes to the backlog.** Every other security or credential
   finding goes to a backlog issue (labeled `found-while-working`, no milestone unless it serves one)
   and the PR or task continues. The finding is listed in one line in the next
   morning report (the check-in PR body). Severity-based exceptions are the hard
   stops above, nothing else. The narrowed rules apply to work dispatched after
   this decision merges.
3. **`risk:critical` narrows.** It covers changes that take effect live on
   credentials, secrets, production data, approval or review enforcement
   (branch protection, required checks, the merge gate code paths when
   deployed), or backup and restore of production data, or that can cause severe production disruption (for example scaling a production workload to zero or removing a production Service) or that widen external exposure or authorization (for example a public Ingress host, removing authentication middleware, or a broader RBAC or Kule role). Those two criteria apply to changes that take effect live (at merge, for example through Argo CD auto-sync, or at rollout). Inert code that would have such an effect only when activated is `risk:high` at most (unless it removes or weakens an approval gate, a review requirement, a credential boundary or a backup/restore safeguard), because its first activation is the Owner's. Docs-only changes to
   governance text, and inert code that has no effect until the Owner installs,
   enables or syncs it, are `risk:high` at most; the orchestrator merges them in
   the day shift after its deep review, except that a change to a rule file
   (rule 4) is merged by the Owner. A docs-only change or inert code that removes or weakens
   an approval gate, a review requirement, a credential boundary or a
   backup/restore safeguard stays `risk:critical`. The orchestrator still does
   the live rollout of a merged non-critical PR that is already live by merge
   (Argo CD auto-sync). For inert code, the step that first makes it live
   (install, enable, a first sync of a new app, a flag flip) is the Owner's.
4. **Rule files are merged by the Owner.** (Amended 2026-12-10: the
   orchestrator may merge a rule-file PR the Owner approved at its exact head
   in chat, see [the chat-approval decision](2026-12-10-rule-file-merge-on-chat-approval.md).) Changes to rule files that bind the
   orchestrator or agents are merged by the Owner regardless of risk tier. Rule
   files are `CLAUDE.md`, `AGENTS.md`, `docs/agents/roster.md`, everything under
   `decisions/`, the PR risk policy in `docs/github-labels.md`, and
   `.claude/skills/`, and every document in `AGENTS.md`'s Binding documents
   table. No exact-head approval ritual is needed unless the PR is
   `risk:critical`. The orchestrator must not amend the rules that govern it by
   its own merge.
5. **Orchestrator conduct.** Reversible or trivial actions (cleaning temp
   files, re-running a check, renaming a test, a doc fix, opening a backlog
   issue labeled `found-while-working`) are done and reported, not asked about. The orchestrator asks only for
   irreversible actions, Owner-only actions, the hard stops, or when two
   instructions conflict.
6. **Conflicts.** When a scheduled task or an older instruction conflicts with a
   newer Owner instruction (example: on 2026-11-30 a one-shot task asked to
   merge [#2328](https://github.com/yesvus/ops/pull/2328) at the start of the
   day shift while the Owner had asked to keep the window closed), the
   orchestrator does not act on either side's action; it asks the Owner.
7. **Unchanged.** The dispatch window and its opening by the Owner's merge of
   the check-in PR; current-head Titiz review, required CI and thread resolution
   before any merge; night shift merges only `risk:low` and `risk:medium`;
   secrets never pasted in chat; Owner-only list items other than those
   reclassified by rule 3. Rule 4 adds the rule files to what the Owner merges.

## Consequences

A finding that is not a hard stop no longer blocks a PR; it is tracked in the
backlog and reported the next morning. `risk:critical` shrinks to live effects,
severe production disruption and wider external exposure or authorization from changes that take effect live, so inert code and governance text that does
not weaken a gate reach the orchestrator's day-shift merge as `risk:high`, except
that rule-file changes (rule 4) are merged by the Owner. A docs-only change or inert code that
weakens an approval gate, a review requirement, a credential boundary or a
backup/restore safeguard stays `risk:critical`. The tier labels and the review
depth they set are otherwise unchanged.

This record narrows the `risk:critical` definition and the security-finding
handling, and names who merges rule files, in [PR risk labels](../docs/github-labels.md#pr-risk-labels),
[the agent roster](../docs/agents/roster.md), [CLAUDE.md](../CLAUDE.md) and
[AGENTS.md](../AGENTS.md). The check-in operating model and the day and night
shifts decisions are otherwise unchanged.

> Superseded by item 7 of [the Kanban flow decision](2026-12-03-kanban-flow-and-owner-column-limit.md): the shifts are retired; `risk:high` merges, merges to Argo CD auto-sync production paths and live rollouts run only from 08:00 to 22:00 Europe/Istanbul.

Claude (orchestrator), on behalf of @yesvus
