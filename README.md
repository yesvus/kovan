# Kovan

Kovan is an agent orchestrator for GitHub. You talk to one Kovan, and it runs the work across your repositories.

- **One Kovan per owner.** One Kovan manages several repositories, and each repository carries its own policy.
- **Two GitHub Apps.**
  - **Kovan**: issues, milestones, projects, review requests and merge.
  - **Kovan Worker**: contents and pull requests only.
- **Executors behind ACP.** Coding agents run behind the [Agent Client Protocol](https://agentclientprotocol.com). The first supported executor is [opencode](https://opencode.ai).
- **Risk-tiered review.** An independent reviewer checks every pull request, and the owner approves high-risk changes.

## Status

Alpha — my personal development setup, shared as-is, no support.

The repository includes dispatch planning, GitHub integration, and job runner
tools under `tools/kovan/`. It also contains documentation, RFCs, decision
records, and tests.

## License

[Apache-2.0](LICENSE)
