# LifeOS Phase 2 verification

Phase 2 adds trusted execution contexts, centralized authorization, an audited core command path and owner decisions for durable task proposals. Phase 2 starts from Phase 1 commit `890c0de`. The independently reviewed runtime is `eb86a38`.

| Verification | Observed result |
| --- | --- |
| Phase 1 baseline on an isolated PostgreSQL volume | 49 tests passed without an OpenRouter key |
| Final TypeScript and Python image, new Compose project and PostgreSQL volume | 100 tests passed without an OpenRouter key |
| Synthetic Phase 1 archive restored into a separate database | `0006_lifeos_core` upgraded to `0009_proposal_snapshot`. Authenticated requests read the original task, note and document and replayed the saved chat turn. The vector still had 1536 dimensions. |
| Owner approval on the upgraded copy | An L1 submission remained pending. Owner approval and its replay returned the same task ID. PostgreSQL contained one resulting task and one mutation audit event. Anonymous proposal access returned 401. |
| Code review | Four task-level reviews and a whole-branch review. Scoped re-reviews cleared the snapshot-integrity, documentation and shared-writer findings. |

The automated tests exercise permitted and denied scopes, concurrency, receipt replay, proposal expiry and staleness, injected PostgreSQL failures and atomic rollback. The suite emits an existing Starlette TestClient deprecation warning.

## Decisions and limits

- Existing category routes remain the owner API for area policy. Owner goal edits, area policy changes and core deletes retain the strong `If-Match` contract.
- The scoped registry supports task creation, updates and deletion. It derives effective area from links and checks the current area policy. L2 can create authorized backlog tasks. Other supported scoped changes require owner approval. Broader workflows need explicit registry entries and their own tests.
- The Phase 1 advisory lock serializes short mutation transactions and protects the proposal, task, receipt and audit during application. Write throughput beyond the single-owner use case would require revisiting this lock.
- Proposal snapshot verification remains separate from the exact-request receipt digest. Pending proposals from the unreleased `0008` preview lack a trusted snapshot and conflict on approval. Their existing terminal results still replay.
- The audit records applied core effects without their payloads. Non-applied proposal decisions retain status and time with the proposal. The routed chat and model tools still read only. Workflow submissions use the internal API and explicit backend-issued grants.
- The release rehearsal used synthetic data. A real installation upgrade requires its own backup, isolated restore and authenticated smoke checks. Keep the saved Phase 1 image with the backup for recovery.

See the [Phase 2 contract](phase2.md), [upgrade and rollback runbook](migration-phase2.md) and [roadmap](../ROADMAP.md).
