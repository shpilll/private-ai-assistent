# LifeOS Phase 4 verification

Phase 4 adds provider-independent assistant turns, bounded read tools, explicit memory, and a structured owner command API. It builds on Phase 3 commit `79ff9c9`. [Phase 4 architecture and API](phase4.md) · [Upgrade and rollback runbook](migration-phase4.md)

## Release checks

| Check | Result |
| --- | --- |
| Phase 3 baseline | 194 tests passed with a separate PostgreSQL volume at `0012_plan_proposals`. |
| Clean candidate | Compose project `lifeos-phase4-release-1216` built the application, started the database, API, and indexer on a new volume and passed Compose readiness, and reported `0015_owner_action_proposals (head)`. The OpenRouter key was empty. |
| Full Phase 0–4 regression | All 311 tests passed in 118.238 seconds using `python -m unittest discover -s tests -q` in the clean Compose API container. |
| Archive upgrade | The candidate upgraded an independent PostgreSQL restore from `0012_plan_proposals` to `0015_owner_action_proposals`. The owner HTTP probe checked authorization, original area and task history, note, document, the 1,536-dimensional vector, exact chat replay, and the original Phase 2 and 3 approval results and seals. |
| Restart and exact replay | The upgraded deployment wrote a task and explicit preference in one command, with one audit for each. After a Uvicorn restart the same UUID and payload returned the original receipt. Changed reuse returned HTTP 409. No duplicate data or audits appeared. |
| Rollback | A separate empty database restored the `0012` archive. The exact original image, `sha256:05ace9d133e9e717b4c9094140996f86ad628b1273762bc269dd2a8be7d1eeae`, booted against the recovered schema and passed the legacy probe. The upgraded copy remained available. |
| Operator runbook | A second synthetic rehearsal created a fresh custom archive and pinned image export. It compared values in 18 legacy tables after upgrade and recovery and exercised rejection of an altered backup, populated target, unexpected database, wrong upgrade revision, and wrong rollback image ID. |

The full suite covers the eight scripted Phase 4 scenarios and focused cases for owner authentication, invalid tools and object versions, untrusted retrieval, concurrency, rollback, context TTL and clear, bounded requests, and failure without automatic provider fallback. The suite emits an existing Starlette TestClient deprecation warning.

## Independent review

| Scope | Verified commit | Result |
| --- | --- | --- |
| Provider runtime and transient context | `46c8949` | Specification and quality approved after transport cleanup and deadline fixes. |
| Structured command receipts | `7c3f409` | Specification and quality approved. |
| Explicit memory and index lifecycle | `40f0978` | Specification and quality approved. |
| Owner action proposals and plan bridge | `61f65f6` | Specification and quality approved after checking proposal expiry under the Note lock. |
| Bounded assistant reads and previews | `a4adb32` | Specification and quality approved after snapshot, privacy, and UTC availability fixes. |
| Protected API and scripted scenarios | `8e35843` | Specification and quality approved after protecting the current reply budget from cached history. |
| Contracts and recovery | `1896d46` | Specification and quality approved after checking both live connection targets before writes, reproducing a failed cutover, and documenting exact decision results. |
| Whole branch | `1896d46` | Specification and quality passed. The review found no Critical or Important issues. |

[Phase 4 implementation plan](../superpowers/plans/2026-12-15-lifeos-phase4.md)

## Decisions and limits

- Authenticated clients submit explicit structured commands. The assistant generates previews for review. A sensitive proposal needs a separate owner decision through the existing approval routes.
- Advanced chat context stays in the API process. TTL, explicit clear, process restart, and routing to another worker can remove access to prior turns. Legacy chat archives remain accessible. Durable command receipts replay independently of the model and context.
- Optional history retains the newest complete pairs that fit while reserving a capped share of the remaining context budget for a reply. Explicit memory saves typed entries supplied by the owner. Notes may be indexed through the existing RAG path.
- The configured free model can be throttled, withdrawn, or behave differently across providers. Free routing is the default with bounded retries. Scripted and no-key checks exercise application behavior. Actual model quality and availability are unmeasured.
- Supported provider timeouts and the application turn deadline bound the normal request path. A custom blocking transport must honor its own timeout. The loop deadline does not cancel an already-running database statement.
- An unresolved open-ended calendar event uses its start day when known. Exact-instant reads conservatively examine up to 72 hours of prior starts. Ambiguous dates and references need clarification.
- A logical PostgreSQL restore can assign new row transaction identifiers. Recheck pending version-bound proposals after restore. The rehearsals verified exact replay of terminal historical decisions.

All runtime checks used synthetic data on isolated projects. No live model or personal installation participated.

## Deferred review items

- When a custom injected transport fails both opening a stream and closing the client, cleanup can mask the first error. Both failures retain sanitized, retryable classifications.
- Reviewing a goal category change can read shared dependency versions repeatedly under the transaction lock. This can lengthen review for goals with many links.