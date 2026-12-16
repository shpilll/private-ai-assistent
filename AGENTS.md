# LifeOS development workflow

Use the original `AI-ass` checkout and the `dev` branch for ongoing LifeOS development. Keep `master` for stable releases. Preserve prior phase commits as part of the shared history.

Use separate worktrees and per-phase branches only when the owner directly requests them. Apply the creation steps in `superpowers:using-git-worktrees` only with that authorization. If a Superpowers workflow requires a new worktree and the owner has given no such permission, report the conflict before creating one.

Use these Superpowers skills for phase work.

- `superpowers:subagent-driven-development`
- `superpowers:writing-plans`
- `superpowers:test-driven-development`
- `superpowers:verification-before-completion`

For each task, reproduce the missing behavior with a test, implement the smallest complete change, and get independent specification and code quality approval. Commit the reviewed task and update the local `progress.md` ledger with the test and review evidence and the next task. Keep review artifacts in the plan's ignored Superpowers workspace.

At the end of each phase, run the full no-key regression on a fresh isolated Compose project. Rehearse schema upgrades and recovery with synthetic restore data when migrations change. Check the outgoing history for secrets and push the verified `dev` branch to `origin` without rewriting history.

Use the current phase brief and the versioned contracts for acceptance criteria. The owner's local `LIFEOS_PROJECT.md`, `CODEX_PROMPT.md`, and `.env` can contain private information. Keep them out of commits. Use explicit disposable Compose project names and configurations for tests. The owner's installation and PostgreSQL volume stay outside development checks.
