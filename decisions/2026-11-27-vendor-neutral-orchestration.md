# Vendor-neutral orchestration

- Status: accepted, superseded in part by [Agent GitHub identities](2026-11-29-agent-github-identities.md) (the provision that the orchestrator uses the Owner account and has no separate identity)
- Tracking: [#2088](https://github.com/yesvus/ops/issues/2088)

## Context

Orchestration should not depend on one vendor's session, model or account.
Dispatch, review and merge policy must survive a change of runner or model.

## Decision

- Do not depend on one vendor's orchestrator long term: the budget is limited
  and lock-in is a risk.
- Own the features we value in-house instead of relying on one vendor's
  product: PR and webhook event subscriptions through Kanca
  ([#1951](https://github.com/yesvus/ops/issues/1951)), and web or phone
  control of sessions through OpenCode web.
- Check monthly whether a frontier model is available for orchestration at
  about $100 per month from another vendor, and record the result on the
  tracking issue ([#2088](https://github.com/yesvus/ops/issues/2088)).
- Dispatch, review, merge and approval policy lives in the repository.
- The orchestrator posts from the Owner's account. There is no separate
  orchestrator bot identity.
- Target: batch jobs push and open PRs as the restricted developer GitHub App
  (#2088); until then they use the existing batch path. Agent writes move to the
  two GitHub Apps per [the agent GitHub identities decision](2026-11-29-agent-github-identities.md)
  once slice 2 activates.

## Consequences

- Until the slice 2 identity cutover, because the orchestrator posts as the Owner, agent-written text carries the
  authorship line defined in `AGENTS.md`.

Claude (orchestrator), on behalf of @yesvus
