# LifeOS Phase 6 verification

Candidate code `8b31b449e1d67217254c05f9a34b4559e205ccd0` extends the Phase 5 baseline `3daa8ab`. The isolated Compose candidate used a fresh PostgreSQL volume and an empty OpenRouter key. The pinned API and worker image is `sha256:4eb176722315a0c32e2ffaef79ae0b39f7407740bfa450099865a7bd234fa66e`.

## Runtime and regression

All 387 tests passed in 273.482 seconds in the fresh Compose API container at `0020_scheduled_plan_proposals`. The opt-in worker produced one saved evening report and notification. A worker restart and a separate `--once` run preserved the exact job, report, and inbox record. Notification delivery was verified with the test transport, including retry and lease recovery.

## Backup, upgrade, and recovery

The synthetic `0018_learning_records` archive had SHA-256 `da2386a2240f3747c24a6cd64bb68d62870647c838cf6af1fcb3f71b4ca50470`. One restored copy upgraded to `0020_scheduled_plan_proposals`. Row counts and content fingerprints matched for all 24 original public tables. Owner reads, tracker history, vectors, archived chat replay, proposal seals, and historical receipts all passed. The candidate refused a direct Alembic downgrade and directed recovery to the verified archive.

A separate empty database restored the same archive with the exact Phase 5 image `sha256:4727869af2e60e04efed397261bc40b960464c34fc2e7c32f8521883fddf935a`. It retained head `0018_learning_records` and matched all 24 table fingerprints and old runtime checks.

## Risk review

Independent review covered queue locks and retry clocks, scoped scheduled planning grants, historical approval seals, reminder batching and DST, and export disclosure and format safety. The final integration review approved the listed code after fixing the upcoming-deadline reference time and recurring plan conflicts. Focused PostgreSQL regressions reproduced both defects before verifying the fixes.

[Phase 6 API](phase6.md) · [Upgrade and recovery](migration-phase6.md)
