# LifeOS Phase 5 verification

Phase 5 extends the original repository on `dev` from `cc05a5d`. All work and review used the existing checkout. [Phase 5 API](phase5.md) · [Upgrade and rollback runbook](migration-phase5.md)

## Release checks

| Check | Result |
| --- | --- |
| Baseline | A fresh PostgreSQL Compose project at `0015_owner_action_proposals` passed 311 tests in 132.844 seconds with an empty provider key. |
| Candidate | The code at `76f8d9d` built in the new `lifeos-phase5-release-1218` Compose project on a fresh PostgreSQL volume. Compose readiness passed at `0018_learning_records (head)` with an empty OpenRouter key. |
| Full Phase 0–5 suite | All 349 tests passed in 223.170 seconds in the clean Compose API container. The suite emitted the existing Starlette TestClient deprecation warning. |
| Backup and upgrade | An isolated PostgreSQL restore of a verified `0015_owner_action_proposals` archive advanced to `0018_learning_records`. The rehearsal preserved the original task history, plan approval, note, document, 1,536-dimensional vector, archived chat, approval results and seals, and the Phase 4 task and preference receipt. |
| Separate pinned recovery | A second empty database restored the same `0015` archive. The exact Phase 4 image `sha256:53f6410b3ce897eb1ceabc0ed1633b420058c1fc3fc836805d8331515721cafa` passed owner authorization, old data checks and receipt replay. The upgraded copy remained available. |
| Restart and exact replay | An authenticated command saved a 90-minute activity, two explicit records and one review task. A separate timer remained active across a Uvicorn restart. The learning, start and stop receipts replayed exactly. Changing a recorded command payload returned HTTP 409, with no duplicate activities or evidence. |

## Independent reviews

| Scope | Commit | Result |
| --- | --- | --- |
| Activity ledger | `1647e4d` | Independent specification and quality review passed after fixing omitted area handling. Final focused 8 and full 319 tests. |
| Timers and task completion | `9124648` | Specification and quality passed. Final focused 13 and full 324 tests. |
| Learning roadmaps and topics | `6eb78a5` | Specification and quality passed after guarded migration recovery and archive-link checks. Final focused 6 and full 330 tests. |
| Learning evidence and review tasks | `a9005c0` | Specification and quality passed after making assessments optional for factual evidence. Final focused 13 and full 337 tests. |
| Actual time and learning aggregates | `4f80e4f` | Specification and quality passed. Final focused 5 analytics plus 26 tracker tests and full 342 tests. |
| Structured commands and previews | `3cc5306` | Specification and quality passed. Final focused 5 integration tests and full 347 tests. |
| Bounded assistant reads | `76f8d9d` | Specification and quality passed. The two tracker-read tests and the full 349-test suite passed. A controller probe also verified one configured two-row cap against a request for 50 rows. |
| Contracts and recovery runbook | `b5502ad` | Specification and quality passed after adding rollback archive checks and a single exact candidate pin. Rehearsed same-origin examples, successful cutover, failed upgrade at 0017 and recovery on the original image. |
| Whole Phase 5 | `040e011` | Specification and quality passed across the phase and the scoped review of the final contract clarifications. The review found no Critical or Important issues. |

During Task 2 an independently restored synthetic archive at `0015_owner_action_proposals` upgraded to `0016_activity_tracker`. The process read the original history, approvals, note, document, embedding and Phase 4 receipts. An active timer survived a real Uvicorn restart. Stopping its exact ID twice produced one activity and the same result, with two audit rows for the start and stop and no change to the linked task. The final release checks repeated the cross-phase proofs against the new head.

## Decisions and limits

- Recorded dates and UTC start and end have separate meaning. An explicitly reported duration is attributed to the reported date. A timed span uses whole-second absolute bounds. The scheduler's local-day implementation handles supported DST changes. UTC is used when the owner has yet to select a zone.
- A manual duration and a timestamped interval for the same task or unlinked area cannot occupy the same captured day. Identical duration-only entries for the same work scope are rejected. Corrections use the existing record and strong ETag. Task and area deletions can combine historical accounting identities through nullable links, while keeping the underlying activity rows.
- A task can be completed without recording time. A timer stop keeps task state. Combined completion applies the explicit reported result and time in the same transaction as the core task and audit updates.
- Tracker deletes are versioned cancellation or archival. Explicit learning results come from owner-directed input. Phase 5 uses the established owner boundary, approval system and command receipt transaction.
- Previews validate each action against committed state. A batch with individually valid actions can still conflict during execution. The transaction rolls back every effect when any action fails.
- A task deletion can detach a still-running timer. If a separate taskless same-category duration report overlaps its day, stopping the timer returns 409 and retains the timer. The isolated rehearsal verified this after an API restart and confirmed exact cancellation. Stop a running timer before deleting its task to avoid the accounting conflict.
- A factual learning record can omit assessment. Archive and restore keep the last explicit status. Previously attached IDs can remain in history when their records are deleted, and the live approval or repeat-task route still requires exact version and scope checks.
- Completed task counts use currently done tasks with recorded completion times. Unscheduled needs-review topics have a null review date and do not count as overdue.
- Provider testing uses scripted fakes and no-key operation. Real model quality and service availability remain unmeasured.

[Implementation plan](../superpowers/plans/2026-12-17-lifeos-phase5.md)
