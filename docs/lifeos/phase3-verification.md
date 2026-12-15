# LifeOS Phase 3 verification

Phase 3 extends the Phase 2 backend from `743a410` with an owner calendar, deterministic ranking and daily planning, revision history, and adaptation through the existing proposal system. Development and verification used the local `codex/lifeos-phase3` worktree. The verified application commit is `cf1e494`. The API lives in `backend/app/scheduling`, `backend/app/planning`, and the existing approval service. [Phase 3 design and API](phase3.md)

## Release checks

The baseline and release checks used PostgreSQL 16 with pgvector. The final candidate was verified on December 15, 2026.

| Check | Result |
| --- | --- |
| Phase 2 baseline | A fresh PostgreSQL volume at `0009_proposal_snapshot` ran all 100 tests without a model key. |
| Candidate build | Compose project `lifeos-phase3-release-final-1215` created a new volume and reached healthy DB and API status. Alembic reported `0012_plan_proposals (head)`. The API confirmed its OpenRouter key was empty. |
| Full Phase 0–3 regression | `docker compose --env-file .env.example -p lifeos-phase3-release-final-1215 exec -T api python -m unittest discover -s tests -q` passed all 194 tests in 64.062 seconds. |
| Independent restore | PostgreSQL 16.16 restored a seeded custom-format archive into the empty database `lifeos_phase3_rehearsal_reviewed` with `pg_restore --single-transaction --exit-on-error`. The candidate image applied `alembic upgrade head` from `0009_proposal_snapshot` to `0012_plan_proposals`. |
| Authenticated rehearsal | The anonymous settings read returned 401. The owner read the original task deadline, note, document and approved task proposal, whose original `task_id` result replayed. The owner set an IANA zone, recorded a fixed event and free interval, generated a ranked draft, and approved it through a persisted plan proposal. |
| Restart and replay | A new Uvicorn process returned the same active revision, ETag and approved decision. PostgreSQL retained exactly one active revision, one plan activation audit row, and the original 1,536-dimensional document vector. |
| Runbook and rollback | The documented commands restored and upgraded separate disposable projects. Negative checks caught missing and invalid backups, effective database target drift, and a later candidate Alembic head before migration. Rollback booted the exact saved Phase 2 image on a separate restored `0009` database, with the upgraded test database retained. |

Focused PostgreSQL fixtures verify existing customized area priorities, relationships, histories, task deadlines and statuses, pending deletion rows, chat records, note and document content, vectors, audit rows, and exact legacy proposal and receipt data. They also verify the new calendar indexes, one active plan per date, and downgrade refusal. The full suite covers DST, date-only deadlines, ordered draft replacement, changed planning inputs, concurrent decisions, repeat approvals, and transaction rollback on database failure. The initial candidate passed 190 tests on its own clean volume. After whole-branch review, four new regression tests caught elapsed slots at sealing and approval, missing overload warnings for short manual slots, and missing ongoing overlaps in the active conflict view. Each reproduced the issue before `cf1e494`. The clean-build checks and archive restore were repeated with the corrected candidate. [Upgrade and rollback runbook](migration-phase3.md)

## Review

| Scope | Verified commit | Independent review outcome |
| --- | --- | --- |
| Calendar and availability | `546a6c3` | Spec and quality passed after fixing consistent reads and disjoint historical dates. |
| Ranking and placement | `84e6603` | Spec and quality passed after effective local deadline and duplicate identifier fixes. |
| Durable revisions | `a889c5d` | Spec and quality passed after scoping manual draft dependencies to selected tasks and relevant completion facts. |
| Owner approval and adaptation | `57e3938` | Spec and quality passed after removing context-only promotion. The persisted decision transaction owns promotion. |
| Migration tests and contracts | `a08fcf8` | Spec and quality passed after tightening checksum, target and exact image head checks. |
| Whole branch | `cf1e494` | Independent review of the full branch and scoped re-review of the fix wave passed. No open findings. |

[Phase 3 implementation plan](../superpowers/plans/2026-12-14-lifeos-phase3.md)

## Implementation decisions and limits

- The owner selects an IANA zone. Timestamp input includes a UTC offset or `Z`. Saved full-day availability keeps its original UTC bounds after a zone change. Wall-time input without an explicit offset would require an additional input contract.
- An open-ended event makes the remainder of its start day uncertain. The owner can supply an actual end through an event edit.
- The unconfigured reserve uses a technical default of 30 minutes. Reserve and workload are owner settings. Ranking weights can be tuned in Python. Placement uses the first contiguous interval that fits, which can leave work unscheduled even if a different ordering would fit more work.
- Plan snapshots use typed JSONB and retrieve current task status separately. The shared core advisory lock keeps snapshots and writes coherent. It can serialize concurrent requests. Extensive analytics across plan items may later need normalized storage.
- A verified owner initiates and decides plan proposals. Automated proposal submission would need an explicit trusted adapter and policy.
- An unusual historical local date with disjoint intervals returns a diagnostic. The calendar exposes each supported local day as one contiguous UTC interval.
- The proposal path checks the current UTC clock under the transaction lock and allows an underway slot until its end. Fully elapsed timed slots conflict at sealing or first approval. This rule leaves saved history and terminal replay intact. Accepting retrospective slots would require a distinct owner rule.
- An explicit manual slot can be shorter than a known estimate. The budget counts its actual length, while `slot_estimate_shortfall` reports the missing time and urgent work contributes to `urgent_overload`. Automatic splitting would require a separate placement rule.
- Logical PostgreSQL restores assign new transaction IDs. Old pending approvals or deletion confirmations can conflict on their stored version after a restore. Saved terminal task decisions replay through their existing receipts. The test suite also emits the inherited Starlette TestClient deprecation warning.

All release exercises used isolated synthetic databases. The branch and verification worktree are local.
