# Kovan architecture

Status: draft target architecture, 2026-12-07. Tracking: #7 (sandboxes), #10 (naming), #4 (engine).

## Context

Kovan fits coding agents into the workflow you already have: issues in, verified PRs out, your approvals in between. Low-risk work flows; high-risk work waits for you, and agent work stays within your budget. Each part has its own role:

- **Decisions:** a frontier-model orchestrator makes them.
- **Code:** executor models write it, in disposable sandboxes.
- **Review:** an independent reviewer checks every pull request.
- **High-risk gates:** they stay with the owner.

Kovan is in early development. Version 1 targets GitHub, and the parts that touch outside tools are adapters (see Modular by design). Every diagram shows the **target** state; today's equivalents are in the tables and the linked issues.

Work moves across a **Kanban** board: Backlog, Todo, In progress, In review, Waiting Human and Done. Work-in-progress limits keep each column flowing, and agents pull from Todo as slots free up. The orchestration core builds on the model of OpenAI's [Symphony](https://github.com/openai/symphony): a long-running service turns tracker issues into isolated, per-issue agent runs and hands them off for human review. Kovan adds:

- risk-tiered review and merge;
- routing across several agent vendors that keeps work within your budget;
- a steward between the owner and the orchestrator.

```mermaid
flowchart LR
    owner(["Owner"])
    steward["Steward<br/>the owner's assistant"]
    orch["Orchestrator<br/>headless, always running"]
    intake["Event intake<br/>receive-only"]
    kovan["Kovan"]
    gh[("Git platform<br/>issues, board, PRs, CI")]
    rev["Reviewer<br/>independent PR review"]
    exec["Executors<br/>coding agents"]
    quota[("Quota telemetry")]

    owner <-- "chat" --> steward
    steward -- "decision, signed comment" --> gh
    steward <-- "messages" --> orch
    owner -- "merge, approve, sync" --> gh
    orch -- "Waiting Human card" --> gh
    gh -- "webhook" --> intake
    intake -- "wake" --> orch
    orch -- "dispatch, merge" --> kovan
    kovan -- "claim, PR, merge" --> gh
    kovan -- "job" --> exec
    exec -- "commits" --> kovan
    gh -- "review request" --> rev
    rev -- "findings" --> gh
    quota -- "utilization" --> kovan
```

## Principles

- **Declarative work:** an issue states the outcome and how to check it (acceptance commands), not the steps. Agents work best toward a stated end state, and the result can be verified against it.
- **Every change is a pull request:** code, docs, configuration and infrastructure all land as PRs, never as direct writes. The PR is the unit of work, review and rollback.
- **Review scales with risk:** every change gets CI and an independent review of the current head. Its risk tier decides how deep the acceptance review goes and who merges it.
- **Reconcile, don't script:** the board follows the actual state of PRs and CI, the way a controller reconciles desired and observed state.

## Roles: steward and orchestrator

The owner works with the steward, an interactive assistant. The orchestrator runs headless and reaches the owner through the board.

The steward is also where the owner thinks things through: research, design and architecture decisions happen in conversation with it. What gets decided leaves the chat in one of two ways:

- **Durable decisions** go to GitHub: an issue, a decision record, or a comment on the item it affects.
- **Operational steering** goes to the orchestrator as a direct message, for example a priority change or a hold.

The git platform is the shared, durable channel:

- **Orchestrator to owner:** a card in the Waiting Human column, with a Human step of `Decision`, `Merge` or `Hands-on`, the options and a recommendation.
- **Owner to orchestrator:** the steward records the owner's decision as a signed comment, and the orchestrator wakes on the event.

The steward and the orchestrator can also message each other directly. Today that runs on Claude Code's session messaging; an open agent-to-agent protocol such as A2A is a possible later target. Messages carry context and requests; anything that needs to last is also written to GitHub.

|  | Steward | Orchestrator |
| --- | --- | --- |
| Works with | The owner (chat, in the owner's language); the board (signed comments); the orchestrator (messages) | The board, PRs and comments; the steward (messages) |
| Runs | When the owner writes, interactively | Headless and continuous; holds the lease, wakes on events |
| Does | Research, design and architecture with the owner; summarizes cards, asks for decisions, records them, keeps the board tidy, docs | Picks work, writes scopes, dispatches, reviews diffs, starts fix rounds, merges within risk gates |
| Identity | Acts on the owner's behalf and signs every post | The Kovan App |

```mermaid
sequenceDiagram
    participant OW as Owner
    participant ST as Steward
    participant GH as GitHub
    participant OR as Orchestrator
    OR->>GH: Waiting Human card (Human step, options, recommendation)
    ST->>GH: read cards
    ST->>OW: summary + recommendation
    OW->>ST: decision
    ST->>GH: signed comment (decision)
    GH-->>OR: event, wake
    ST-->>OR: message (context, steering)
    OR->>GH: act (dispatch, merge)
    Note over OW,GH: Owner steps such as merge, approve and sync also collect in Waiting Human
```

The steward brings cards to the owner when a decision or an owner step is due, and the owner clears them in batches. A configurable limit on the Waiting Human column holds back new work that would land there.

## Why a steward

With agents, implementation is fast. A decision that would take a week to build by hand lands in an hour, so it is cheap to build the wrong thing and costly to undo it: reversals churn PRs, reviews and the board. The pace that matters is not how fast code lands but how predictably work moves toward what the owner actually wants.

The steward is where the thinking happens before work is dispatched:

- **Discuss before dispatch:** options, trade-offs and prior art are talked through first, so scopes reach the orchestrator settled.
- **Learn:** the owner learns the domain and the system with the steward (research, surveys, explanations), so decisions are informed rather than reactive.
- **Decide once, record it:** a decision lands as an issue or decision record with its reason, so it is not re-argued or quietly reversed later.
- **Batch the owner's attention:** Waiting Human cards are cleared in sittings, not as a stream of interruptions.

Why not talk to the orchestrator directly? The orchestrator runs a continuous loop: it watches CI, reviews diffs and refills free slots. An open-ended conversation pulls it out of that loop. While it discusses, dispatches and merges stall, and its context fills with discussion instead of state. Talking to a process that keeps working is distracting for the person too, because its replies arrive between its own tasks. Splitting the roles keeps the orchestrator's throughput steady and gives the owner a calm place to think.

## Components

Kovan has two planes:

- **Control plane:** decides which work runs, when, and on which model.
- **Execution plane:** runs the job in an isolated container and publishes the result as a pull request.

Each of today's shell scripts becomes one of these components.

```mermaid
flowchart TB
    gh[("GitHub")]
    subgraph control["Control plane"]
        mcp["MCP server<br/>orchestrator interface"]
        flow["Flow state machine + reconciler<br/>board columns, Human step"]
        board["Board adapter<br/>GitHub Projects first"]
        planner["Planner<br/>Todo and slot refill"]
        router["Router<br/>tiers, routing table"]
        gates["Gates<br/>quota, Waiting Human limit, lease, time window"]
        engine["Engine<br/>queue, concurrency, retries, durable waits"]
        metrics["Metrics and accounting"]
    end
    intake["Event intake<br/>separate, receive-only service"]
    subgraph exec["Execution plane"]
        ws["Workspace manager<br/>mirror, worktrees, caches, pruning"]
        driver{{"Sandbox driver<br/>docker or kubernetes"}}
        sandbox["Job sandbox<br/>agent CLI + tests"]
        pub["Publisher<br/>push and PR, short-lived token"]
    end

    planner --> router
    mcp --> router --> gates --> engine
    flow <--> board <--> gh
    planner <--> flow
    gh -- "webhook" --> intake -- "wake" --> mcp
    intake --> engine
    engine --> ws --> driver --> sandbox
    sandbox -- "commits on the worktree" --> pub --> gh
    engine --> metrics
```

| Component | Responsibility | Today |
| --- | --- | --- |
| Board adapter | Reads and writes status, priority and Human step | `board-reconcile.py`, `gh` calls in scripts |
| Flow state machine + reconciler | Moves cards between columns from PR and CI state | Reconciler CronJob |
| Planner | Picks work in board order, refills Todo and free slots | The orchestrator, by hand |
| Router | Picks runner and model from the routing table | `routing.py`, `routing.json` |
| Gates | Quota thresholds, per-issue budget, Waiting Human limit, lease, job cap derived from capacity, merge time window, a halt switch that stops all new work | `gates.py`, orchestrator checks |
| Engine | Queue, per-provider concurrency, retries, timeouts, durable waits (for example until CI finishes) | `dispatch-job.sh`, `run-job.sh`, `run-fix.sh`, files; Hatchet under evaluation |
| Event intake | PR, CI and review events; job completion events; wakes the orchestrator | Webhook receiver, `events.log` |
| Workspace manager | Git mirror, per-job worktree, dependency caches; pruning on merge or close, orphan and age cleanup, pause on low disk | Worktrees on one volume, `sweep-tmp.sh` |
| Sandbox driver | Starts a container with limits, mounts, env and network; waits; collects; removes it | Detached processes in one shared container |
| Publisher | Pushes the branch and opens or updates the PR, outside the sandbox | Wrapper inside `run-job.sh` |
| Metrics | Outcomes, fix rounds by runner and model, durations, live and stalled job counts | `metrics.py`, `outcomes.jsonl` |
| MCP server | The orchestrator calls dispatch, status and events as tools, so routing is enforced | `server.py` (partial) |

### Modular by design

Every part that touches an outside tool sits behind an adapter, so a new tool means one new adapter. Version 1 ships the GitHub adapters and the first executors.

```mermaid
flowchart LR
    core["Kovan core<br/>flow, planner, router, gates, engine"]
    subgraph adapters["Adapters"]
        board["Board"]
        git["Git platform"]
        execa["Executor"]
        sand["Sandbox driver"]
        revw["Reviewer"]
    end
    core --> board & git & execa & sand & revw
    board --- b1["GitHub Projects (v1)<br/>Linear, others (later)"]
    git --- g1["GitHub (v1)<br/>Gitea, Forgejo, others (later)"]
    execa --- e1["OpenCode, Claude Code, Codex,<br/>Antigravity (agy), via ACP"]
    sand --- s1["docker, kubernetes"]
    revw --- r1["One review bot (v1)<br/>CodeRabbit, PR-Agent, Copilot (later)"]
```

| Adapter | Version 1 | Later |
| --- | --- | --- |
| Board | GitHub Projects | Linear and other trackers |
| Git platform | GitHub (issues, PRs, CI, Apps) | Gitea, Forgejo and other hosts |
| Executor | Coding agents such as OpenCode, Claude Code, Codex and Antigravity (agy), through the Agent Client Protocol | More agents as they adopt ACP |
| Sandbox driver | docker, kubernetes | GitHub Actions-style runners |
| Reviewer | One independent review bot on each PR | CodeRabbit, PR-Agent, GitHub Copilot code review and other PR reviewers |

## Job lifecycle

A job moves from issue to merge on one worktree:

- **Claim:** a draft PR opens and replaces the issue card on the board.
- **Ready:** the PR is marked ready after the worker commits.
- **Fix rounds:** each starts a new sandbox on the same worktree, and its result is republished and reviewed again.
- **No commit or failure:** the summary is posted on the issue, and the issue returns to its previous status.
- **Merge:** the orchestrator merges through Kovan, with the head pinned and within the risk gates.

```mermaid
sequenceDiagram
    autonumber
    participant O as Orchestrator
    participant K as Kovan
    participant S as Sandbox
    participant P as Publisher
    participant G as GitHub
    participant R as Reviewer
    O->>K: dispatch(issue, scope)
    K->>G: claim, draft PR (card = PR)
    loop first run and each fix round
        K->>S: start in the job worktree
        S-->>K: exit status, summary
        K->>P: publish
        P->>G: push, mark PR ready
        R-->>G: review of the current head
        G-->>K: webhook (review, CI)
        K-->>O: wake
    end
    O->>K: merge(PR, pinned head)
    K->>G: merge within risk gates
    G-->>K: merged or closed
    K->>K: prune worktree
```

## Execution model

Each job runs in its own container, and the convenience of git worktrees stays.

- **Limits:** every job has its own memory, CPU and time limits, so an out-of-memory kill affects only that job.
- **Worktree:** the container mounts only that job's worktree.
  - Worktrees share git objects through a local mirror and start in seconds.
  - The worktree outlives the container, so fix rounds reuse the same tree.
  - It is pruned when the PR merges or closes.
- **Dependencies:** `node_modules` and similar trees are per-job, or come from a cache that is read-only to the sandbox. A trusted step outside the sandbox fills that cache, keyed on the lockfile hash, so one job cannot poison another's dependencies.
- **Credentials:** the sandbox holds only its executor's provider login, read-only. Git platform credentials stay with the publisher.
- **Publishing:** the sandbox never shares the publisher's `.git` common directory. The publisher fetches the job's commits into its own repository, ignores hooks and config the job wrote, and checks the changed paths before it pushes.
- **Network:** egress goes to model APIs, the git host and package registries.
- **Security context:** non-root, minimal capabilities, no service-account token.

### Docker Compose and Kubernetes

Kovan runs on Docker Compose or on Kubernetes. The engine's deployment and the sandbox driver differ; queueing and concurrency live in Kovan's own engine on both.

```mermaid
flowchart LR
    subgraph compose["Docker Compose"]
        c_core["Kovan + engine<br/>+ Postgres"]
        c_drv["docker driver<br/>Docker Engine API"]
        c_job1["job container"]
        c_job2["job container"]
        c_core --> c_drv --> c_job1 & c_job2
    end
    subgraph cluster["Kubernetes"]
        k_core["Kovan + engine<br/>Deployment, Postgres"]
        k_drv["kubernetes driver"]
        k_job1["Job pod"]
        k_job2["Job pod"]
        k_core --> k_drv --> k_job1 & k_job2
    end
```

| Concern | docker driver | kubernetes driver |
| --- | --- | --- |
| Per-job limits | `--memory`, `--cpus` | `resources.limits` |
| Cleanup | `--rm` | `ttlSecondsAfterFinished` |
| Deadline | driver timeout | `activeDeadlineSeconds` |
| Worktree mount | bind mount | volume `subPath` |
| Egress | dedicated network + egress proxy | NetworkPolicy |
| Extra isolation (optional) | gVisor runtime | `runtimeClassName` |

For the long term, a GitHub Actions-style path is under research for a community edition: ephemeral runners, self-hosted on a cluster, Docker runners, or GitHub-hosted runners with no infrastructure.

## Trust boundaries

Agents write code in a sandbox; publishing, review and merging each use their own identity, and the highest-risk changes wait for the owner.

```mermaid
flowchart TB
    subgraph owner_zone["Owner"]
        approve["Highest risk tier<br/>exact-head approval"]
    end
    subgraph edge_zone["Internet-facing"]
        intake["Event intake<br/>receive-only"]
    end
    subgraph kovan_zone["Kovan control plane"]
        app_k["Kovan App<br/>issues, claims, board, review requests, merge"]
    end
    subgraph review_zone["Independent review"]
        rev["Reviewer<br/>posts reviews"]
    end
    subgraph pub_zone["Publisher"]
        app_w["Kovan Worker App<br/>contents, pull requests<br/>per-job token, 1 hour"]
    end
    subgraph sandbox_zone["Job sandbox"]
        agent["Coding agent<br/>provider login only"]
    end
    agent -- "commits" --> app_w
    app_w -- "PR" --> rev
    rev -- "review" --> app_k
    intake -- "event" --> app_k
    app_k -. "highest risk tier" .-> approve
```

- **Executors:** write code and run tests inside their sandbox; the orchestrator decides.
- **Worker App token:** minted per job and scoped to one repository; branch protection keeps the default branch for merges.
- **Kovan App:** writes claims, status and board changes, and performs merges.
- **Event intake:** the internet-facing part; it receives events and hands them to the control plane. It verifies each webhook signature (for GitHub, `X-Hub-Signature-256`) and rejects unsigned or replayed deliveries.
- **Risk tiers:** each repository sets its tiers and merge policy, for example merge windows. The orchestrator merges within them; the highest tier waits for the owner's approval of the exact head.
- **Events:** they update running jobs and wake the orchestrator; new work starts through dispatch.

## Open questions

- **Engine:** Hatchet for Compose installs too, or a smaller built-in queue?
- **Lease:** what replaces the Kubernetes Lease on Compose, for example a Postgres advisory lock?
- **Webhooks:** how are they received without a cluster?
- **Worktree storage on Kubernetes:** one node-local volume, or shared storage? Node-local is simple but pins jobs to a node.
- **gVisor:** does it run the Node and Python test suites on ARM64 nodes?
- **Provider logins:** how do they reach sandboxes on both targets without being copied into images?
- **ACP:** today the runners are plain CLIs. When and how do they move behind the Agent Client Protocol?
- **Agent-to-agent messaging:** the steward and the orchestrator message each other through Claude Code's session messaging today. Should that move to an open protocol such as A2A, so either side can run on another agent platform?
- **Packaging:** one repository, or a core plus separately released adapter modules?
- **Naming the model:** spec-driven development, PR-gated delivery, GitOps for code changes? Which term describes "declarative issues in, gated PRs out" best?
- **Claude subagent executors:** they run inside the orchestrator session, outside any sandbox. Does that exception stay?
- **GitHub Actions-style path:** how are runner contention with CI, secret handling and GitHub lock-in solved?

Feedback on any of these, or on problems this design misses, is welcome.

## Glossary

| Term | Meaning |
| --- | --- |
| A2A | Agent2Agent: an open protocol for agents on different platforms to message each other; a candidate for steward and orchestrator messaging |
| ACP | [Agent Client Protocol](https://agentclientprotocol.com): a standard interface between a client and a coding agent, so Kovan drives different agents the same way |
| MCP | Model Context Protocol: the standard way an AI session calls tools; the orchestrator reaches Kovan through an MCP server |
| Kanban | A pull-based board with work-in-progress limits per column; Kovan's flow runs on one |
| Orchestrator | A frontier-model session that runs headless, picks and dispatches work, reviews diffs and merges within risk tiers |
| Steward | An interactive assistant that works with the owner: research, design and decisions, then records them on GitHub or passes them to the orchestrator |
| Executor | A coding agent that carries out one scoped job in a sandbox |
| Sandbox | The isolated container a job runs in, with its own limits, worktree and network rules |
| Worktree | A git working tree that shares objects with a local mirror, so a job gets its own checkout in seconds |
| Fix round | A follow-up run on the same worktree that addresses review findings or failing checks |
| Risk tier | A PR's risk class (low, medium, high, critical) that decides who reviews and who merges |
| Waiting Human | The board column for items that need the owner |
| Human step | The field on a Waiting Human card that names the owner step: `Decision`, `Merge` or `Hands-on` |
| Lease | A lock that ensures one orchestrator is active at a time |
| Publisher | The step outside the sandbox that pushes the branch and opens the PR with a short-lived token |
