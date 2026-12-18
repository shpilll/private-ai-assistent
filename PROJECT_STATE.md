# LifeOS project state

LifeOS is a personal, single-owner, backend-first assistant. Development uses the original `AI-ass` checkout on `dev`. See [AGENTS.md](AGENTS.md) for the risk-based workflow.

## Current baseline

- Phases 0–5 are published. Phase 5 release commit `3daa8ab` passed 349 tests on a clean PostgreSQL Compose stand with an empty LLM key.
- Schema head `0018_learning_records`. Upgrade from `0015_owner_action_proposals` and recovery on the pinned Phase 4 image were rehearsed on synthetic restores.
- Phase 6, scheduler and reports, is the next planned phase. See the [roadmap](docs/ROADMAP.md).

## Decisions and constraints

- The backend uses FastAPI, PostgreSQL with pgvector, and Docker Compose. Reuse these components where they meet the requirements.
- The owner authorizes writes. Model tools read data and prepare previews. Structured commands apply atomically and retain durable receipts. Existing autonomy policy and approvals govern scoped and sensitive operations.
- Core business endpoints work with an empty LLM key. Long-term memory and learning evidence require explicit owner input. A learning record can preserve the current assessment, and completing a task leaves its linked topic's assessment unchanged.
- The activity ledger stores measured or explicitly reported time. Unknown duration stays unknown, and the active timer survives API restarts. Local dates and UTC instants retain separate meanings.
- Development and release checks use disposable Compose projects and synthetic data. The owner's installation, PostgreSQL volume, and private settings stay outside development checks.

## Reference

- [Owner core API](docs/lifeos/core.md) and [policy and approvals](docs/lifeos/phase2.md)
- [Scheduling and planning](docs/lifeos/phase3.md) and [assistant and memory](docs/lifeos/phase4.md)
- [Activity and learning API](docs/lifeos/phase5.md), [upgrade and rollback](docs/lifeos/migration-phase5.md), and [release verification](docs/lifeos/phase5-verification.md)
