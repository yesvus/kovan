# Agent economics and dispatch

- Date: 2026-11-27
- Status: Accepted, superseded in part (Codex reset rule) by the [check-in operating model](2026-11-27-check-in-operating-model.md)
- Tracking: [#2064](https://github.com/yesvus/ops/issues/2064)

Daily loop and vendor neutrality: [daily orchestrator loop](2026-11-27-daily-orchestrator-loop.md), [vendor-neutral orchestration](2026-11-27-vendor-neutral-orchestration.md).

## Decision

1. **Economics first.** Frontier spend does not go to easy work. The
   orchestrator manages and decides; routing follows
   [the roster](../docs/agents/roster.md) by task class and API list price.
2. **Dispatch MCP ([#2059](https://github.com/yesvus/ops/issues/2059)).** The
   agent names a task class, not a model; the server picks the model from one
   machine-readable routing file. An override needs a reason and is logged. It
   is deployed through ToolHive per
   [RFC 0013](../docs/rfcs/0013-toolhive-mcp-fleet.md), not as an ad hoc
   sidecar. Claude Code subagents (Haiku, Sonnet) do not go through it for now
   because the orchestrator is Claude.
3. **Order of work.** [#2045](https://github.com/yesvus/ops/issues/2045)
   (versioned `run-job.sh`, outcome reporting, `outcomes.jsonl`), then the
   routing file, then #2059, then the dashboard, then
   [#2046](https://github.com/yesvus/ops/issues/2046).
4. **Quota monitoring stays small.** No separate quota project. onWatch stays
   while it works; if upstream onWatch#170 stalls, OpenCode Go usage is counted
   by the dispatch server instead. CodexBar is noted as an alternative source
   (Linux CLI with JSON output, no Prometheus exporter) and is not adopted now.
5. **Codex reset rule.** The Owner holds banked Codex resets with expiry dates
   in the calendar; pressing the reset is Owner-only. The orchestrator tells the
   Owner to press when the Codex weekly quota is exhausted and the natural reset
   is more than a day away. A reset close to expiry is used rather than lost:
   ahead of an expiry, route work that needs judgment to `gpt-6.2-sol` first. A
   reset never justifies sending easy work to sol.
6. **Executor and reviewer share OpenCode Go.** Titiz review legs and
   `deepseek-v4.1-flash` executor jobs use the same account; Titiz timed out
   three of four runs on
   [yesvus/titiz#234](https://github.com/yesvus/titiz/pull/234) while executor
   jobs ran (cause unverified). Do not stack deepseek jobs on a PR that is
   waiting for its Titiz review until this is understood.
7. **PR-Agent trial** is tracked in
   [#2062](https://github.com/yesvus/ops/issues/2062); the bot identity is an
   Owner step in [#1860](https://github.com/yesvus/ops/issues/1860) and is not
   urgent.
8. **`chatgpt` label.** Marks an issue the Owner can run by hand with ChatGPT
   web, which then opens the PR. The orchestrator may apply it to suitable
   issues, in particular when executor quotas are low; only the Owner starts
   the work. The ChatGPT web allowance has so far been separate from the codex
   quota; re-check before relying on it (see the ChatGPT web note in
   `docs/agents/roster.md`). Such PRs are reviewed like any executor PR.
9. **No automated issue triage in this repository.** Labels are applied by
   whoever opens the issue. The orchestrator may still apply the `chatgpt` label (decision 8).
   Titiz PR review stays. The switch is a
   per-repository policy file tracked in
   [yesvus/titiz#229](https://github.com/yesvus/titiz/issues/229).
   Manual repository triage in `docs/github-labels.md` is unchanged.
10. **Review infrastructure is ours.** This is a plan, not yet in force: until
    it ships, Titiz reviews PRs and review is not dispatched to a runner (see
    `docs/agents/roster.md`). Plan as if CodeRabbit review stops when
    its trial ends. The reviewer is Titiz or a self-hosted tool, backed by
    subscription quota through CLI backends rather than pay-per-use API keys; a
    stronger second review leg runs only on risky PRs with a daily cap
    ([yesvus/titiz#235](https://github.com/yesvus/titiz/issues/235)).
11. **Event-driven waiting.** Agents are woken by events instead of polling;
    Kanca ([#1951](https://github.com/yesvus/ops/issues/1951)) is the path for
    it and its progress is not dropped when priorities shift.
12. **Human-steered orchestration.** Work is not fully autonomous; the Owner
    steers with occasional prompts. The orchestrator is the session that
    dispatches executors, reviews, merges and talks with the Owner (today the
    Claude Code main session). An executor-class model never orchestrates.
13. **Steward means the Owner's assistants.** ChatGPT web and separate Claude
    sessions the Owner uses for brainstorming, including from the phone. They
    may read the repository, open issues and PRs, and use Kule. They have no
    dispatch role; their issues and PRs go through the normal classification,
    routing and review.
14. **Image generation stays in milestone 2.** It is not deferred: generating
    icons and assets while building websites raises the quality of the work.
15. **PR risk labels.** Every PR gets one `risk:*` label before merge (see
    `docs/github-labels.md`); `risk:critical` needs Owner approval of the exact
    head.
16. **Ask the Owner only for non-obvious calls.** Reversible tracker hygiene
    (milestone moves, closing verified-done issues, opening gap issues)
    proceeds without asking.

Banked Codex resets (Owner, 2026-11-27): while a banked reset exists, a
near-exhausted Codex weekly quota does not steer routing; work that needs
judgment keeps going to `gpt-6.2-sol` until the weekly quota is exhausted. This
overrides only the weekly-quota routing rule, not the five-hour one. Once the
weekly quota is exhausted, Codex work is routed elsewhere and the orchestrator
asks the Owner to press a banked reset when the natural reset is more than a day
away. Pressing a reset stays Owner-only. Without a banked reset, a
near-exhausted weekly quota still routes work elsewhere.
