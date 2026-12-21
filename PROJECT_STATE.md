# LifeOS project state

LifeOS is a personal, single-owner, backend-first assistant. Development uses the original `AI-ass` checkout on `dev`. See [AGENTS.md](AGENTS.md) for the risk-based workflow.

## Current baseline

- Phase 7 code baseline `ea58186` passed 431 tests on a fresh PostgreSQL Compose stand with an empty LLM key. The optional bot image passed 35 mock and adapter tests without network access. See [release verification](docs/lifeos/phase7-verification.md).
- Schema head `0020_scheduled_plan_proposals`. Phase 6 rehearsed upgrade from `0018_learning_records` and recovery on the pinned Phase 5 image using synthetic restores. See the [upgrade and recovery guide](docs/lifeos/migration-phase6.md).

## Decisions and constraints

- The backend uses FastAPI, PostgreSQL with pgvector, and Docker Compose. Reuse these components where they meet the requirements.
- The owner authorizes writes. Model tools read data and prepare previews. Structured commands apply atomically and retain durable receipts. Existing autonomy policy and approvals govern scoped and sensitive operations.
- Core business endpoints work with an empty LLM key. Long-term memory and learning evidence require explicit owner input. A learning record can preserve the current assessment, and completing a task leaves its linked topic's assessment unchanged.
- The activity ledger stores measured or explicitly reported time. Unknown duration stays unknown, and the active timer survives API restarts. Local dates and UTC instants retain separate meanings.
- Development and release checks use disposable Compose projects and synthetic data. The owner's installation, PostgreSQL volume, and private settings stay outside development checks.
- Phase 6 uses a separate opt-in worker that shares PostgreSQL and the API image. Scheduled plan changes use the existing owner approval path. Reports are deterministic and score only with an owner-configured formula and sufficient recorded data.
- Phase 7 uses a single optional Telegram poller with exact owner and private-chat checks. The bot uses the owner API for business data and SQLite for adapter receipts and buttons. Optional voice recognition uses local model files. Telegram delivery defaults off.

## Reference

- [Owner core API](docs/lifeos/core.md) and [policy and approvals](docs/lifeos/phase2.md)
- [Scheduling and planning](docs/lifeos/phase3.md) and [assistant and memory](docs/lifeos/phase4.md)
- [Activity and learning API](docs/lifeos/phase5.md), [upgrade and rollback](docs/lifeos/migration-phase5.md), and [release verification](docs/lifeos/phase5-verification.md)
- [Automation, analytics, and export API](docs/lifeos/phase6.md) and the [roadmap](docs/ROADMAP.md)
- [Telegram and local voice setup](docs/lifeos/phase7.md)
