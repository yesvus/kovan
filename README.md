# Kovan

Kovan is an agent orchestrator for GitHub. You talk to one Kovan, and it runs the work across your repositories.

- **One Kovan per owner.** One Kovan manages several repositories, and each repository carries its own policy.
- **Two GitHub Apps.**
  - **Kovan**: issues, milestones, projects, review requests and merge.
  - **Kovan Worker**: contents and pull requests only.
- **Executors behind ACP.** Coding agents run behind the [Agent Client Protocol](https://agentclientprotocol.com). The first supported executor is [opencode](https://opencode.ai).
- **Risk-tiered review.** An independent reviewer checks every pull request, and the owner approves high-risk changes.

## Status

Early. Kovan is being moved here from a private operations repository, where it has been running real work. The code lands in stages; until it does, this repository holds only this README and the license.

## License

[Apache-2.0](LICENSE)
