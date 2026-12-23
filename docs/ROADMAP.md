# LifeOS roadmap

LifeOS is a single-owner, backend-first assistant. Each phase has its own acceptance checks and preserves existing PostgreSQL data and no-key workflows.

| Phase | Deliverable and acceptance |
| --- | --- |
| 0 · Baseline | Existing integration suite, architecture inventory and backup/restore baseline. See the [baseline audit](lifeos/baseline.md). |
| 1 · Secure core | Owner authentication and CRUD for areas, goals, projects and tasks without a model key. Idempotent seeds, retained legacy IDs and explicit strong ETag confirmation for sensitive owner writes. See the [owner core API](lifeos/core.md). |
| 2 · Scoped task workflows and approvals | Shared command authorization, L0/L1/L2 policy, audit, versioned proposals and retry-safe receipts. PostgreSQL coverage for stale decisions, scope reassignment, races and rollback. Existing installations require the [upgrade rehearsal](lifeos/migration-phase2.md) before startup. See the [Phase 2 contract](lifeos/phase2.md). |
| 3 · Scheduling and daily planning | Date-aware events, explicit unknown availability, deterministic capacity and ranking, editable drafts and owner-approved revisions. Acceptance includes stale approval conflicts, plans surviving restart, and plan edits preserving tasks and deadlines. See the [Phase 3 API and design](lifeos/phase3.md) and [upgrade and rollback runbook](lifeos/migration-phase3.md). |
| 4 · Assistant orchestration and memory | Opt-in assistant modes, bounded read tools, typed previews, owner-authorized atomic commands, durable replay, and explicit memory. Advanced chat context is temporary. See the [Phase 4 API contract](lifeos/phase4.md), [upgrade and rollback runbook](lifeos/migration-phase4.md), and [release verification](lifeos/phase4-verification.md). |
| 5 · Activity and learning tracker | Manual time and timers, topic status, explicit evidence and actual versus estimated time. Learning progress requires distinct input. See the [Phase 5 contract](lifeos/phase5.md) and [upgrade and rollback runbook](lifeos/migration-phase5.md). |
| 6 · Scheduler and reports | Durable jobs and delivery retries, reminders, daily and weekly reports, adaptation proposals and exports. See the [Phase 6 contract](lifeos/phase6.md) and [upgrade and recovery runbook](lifeos/migration-phase6.md). |
| 7 · Telegram adapter | Owner-only private chat, manual commands, exact confirmations, optional local voice input, and outbox delivery. See the [Telegram setup guide](lifeos/phase7.md). |
| 8 · Local operations and pilot | Windows Docker Desktop, loopback API and Telegram, checked backups and recovery, and bounded logs. Live acceptance passed for `v1.0.0`. The seven-day owner pilot remains pending and VPS deployment is deferred. See the [local operations guide](lifeos/local-operations.md) and [live acceptance record](lifeos/phase8-verification.md#live-acceptance). |
| 8.1 · Conversational Telegram | Natural text and voice, temporary clarification, editable confirmation cards, and manual task flows with buttons. The owner voice check precedes the seven-day pilot. See [Phase 8.1 verification](lifeos/phase8-1-verification.md). |
| 9 · Controlled research | On-demand or scheduled search with provider budgets, deduplication and explicit memory saves. |
| 10 · Telegram Mini App | Calendar, tasks and analytics on the authenticated API with Telegram `initData` verification. |

See [PROJECT_STATE.md](../PROJECT_STATE.md) for the current release baseline and [AGENTS.md](../AGENTS.md) for the development workflow in the original repository checkout.
