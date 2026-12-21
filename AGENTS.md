# LifeOS development workflow

LifeOS is a personal, single-owner application. Prefer the smallest reliable change and reuse existing components. Add infrastructure or abstractions only when a concrete requirement justifies them.

Work in the original `AI-ass` checkout on `dev`. Keep `master` for stable releases and preserve shared history. Separate worktrees and per-phase branches require a direct owner request. Report any conflict with a skill's worktree requirements before creating one.

## Start with relevant context

Start with [PROJECT_STATE.md](PROJECT_STATE.md), the current task, and any relevant phase requirements. Read the affected code, tests, and linked contracts as needed. Expand the search to other documentation or Git history only when it answers a specific question. Reuse recorded decisions and verification evidence when they still apply.

## Choose the workflow by risk

| Task | Workflow |
| --- | --- |
| Simple · documentation, wording, or an isolated mechanical change | Use solo implementation and a focused check. Move up a tier if independent review is warranted. |
| Medium · a bounded change with clear interfaces | Implement directly with targeted tests. Request one independent review when uncertainty about correctness or compatibility makes it useful. |
| Critical or complex · architecture, security and authorization, migrations, transactions, concurrency, or autonomy policy | Use `superpowers:subagent-driven-development` with a scoped plan, a separate implementer, and independent review of requirements and code quality. |

Choose the tier by the consequences of a regression. Reclassify the task if its scope or risk changes. Use `superpowers:writing-plans` when dependencies or risks warrant a written plan, and keep it proportional to the change.

## Verify changes and publish phases

- Use `superpowers:test-driven-development` for business logic. Reproduce the behavior with a failing test, then run the targeted tests for the change and its affected contracts. Use real PostgreSQL for transaction, concurrency, and database integrity checks.
- Verify security-sensitive changes with targeted checks of the affected trust boundaries. For migrations, rehearse upgrade and recovery on an isolated synthetic restore and verify existing data survives.
- Use `superpowers:verification-before-completion` to check the actual outcome. Run the full no-key regression on a fresh, explicitly named Compose project before publishing a phase. Run it earlier when a concrete regression risk calls for broader coverage.
- Check outgoing commits for secrets and private data before publishing verified `dev` to `origin`. Keep `.env`, `LIFEOS_PROJECT.md`, `CODEX_PROMPT.md`, and private artifacts out of commits. Use disposable test configurations and keep the owner's installation and PostgreSQL volume outside development checks.
- Keep ongoing development on `dev`. Promote to `master` and publish an unused stable tag only when the owner authorizes that release and its required checks pass. Prefer fast-forward, preserve remote history, and verify the published refs without force. Record live integration and pilot status separately from automated release checks.

## Keep handoffs compact

Update [PROJECT_STATE.md](PROJECT_STATE.md) when a phase, release baseline, key decision, or blocker changes. Link to the authoritative contract or runbook. For work that needs a handoff, keep one concise progress note with the current commit, verification, blockers, and next step. Keep detailed test or review artifacts in the ignored workspace when needed for release evidence or resuming work.
