# Upgrade LifeOS from `0018_learning_records`

Phase 6 adds the PostgreSQL queue, settings and notification outbox in `0019_automation`. `0020_scheduled_plan_proposals` adds saved worker reports and permits a scoped scheduled origin on plan proposals. The API applies Alembic migrations during startup. The worker shares its image and uses the same database. Keep the worker profile off through backup, upgrade and initial verification. The [Phase 6 contract](phase6.md) covers the API and worker settings.

If the database has an earlier revision, follow the [earlier runbooks](../../README.md#run-locally) in order. The [Phase 5 runbook](migration-phase5.md) has PowerShell helpers for inspecting the selected Compose project, verifying database identity, hashing archives, and rehearsing a restore.

## Save and verify the Phase 5 baseline

1. Use explicit `--env-file`, `-p`, and Compose files for each deployment or lab command. Confirm the selected deployment's API and indexer use the intended PostgreSQL service and database. Verify `alembic current` is `0018_learning_records`.
2. Record the running API image ID, verify `alembic heads` in that image is `0018_learning_records`, and preserve the image under a local rollback tag. Save the image and its SHA-256 if the recovery environment may be on another host. Preserve the deployment Compose files and private env file.
3. Stop the API and indexer before the change window. Take a PostgreSQL custom-format dump with `pg_dump --format=custom --no-owner` on the selected database and verify the SHA-256 after transfer. Retain the archive and checksum together in private storage.

## Rehearse and deploy

1. Start an isolated Compose database with a fresh volume and synthetic credentials. Verify the copied archive hash and restore into a new empty database using `pg_restore --exit-on-error --single-transaction --no-owner`. Keep a second empty database for a separate rollback rehearsal.
2. Build the candidate in the lab project. Verify the image's `alembic heads`, start it against the restored lab database, and confirm the candidate revision with `alembic current`. Exercise health, protected task and tracker reads, historical receipt replay, and the Phase 6 settings and reporting endpoints. Check the original data after migration.
3. Restore the same verified archive to the other empty database and start the pinned Phase 5 image against it. Verify the `0018_learning_records` head and the same Phase 5 data and reads. Record the image ID and archive checksum used in the rehearsal.
4. After the rehearsal, build and start the candidate in the verified deployment project. Recheck schema, health, and authenticated reads. Enable the automation worker only when ready to apply the [configured schedules](phase6.md).

## Recover from a failed deployment

Stop API, indexer, and automation services in the affected project. Preserve the candidate database for inspection. Restore the verified pre-upgrade archive to a separate empty database and point the pinned Phase 5 API and indexer at it. Verify the target identity, old image ID, `0018_learning_records` head, readiness, and existing records before switching traffic. Direct Alembic downgrade is refused. Owner writes made after the archive checkpoint need separate reconciliation. After a logical restore, re-read resource versions and recreate pending approvals whose dependencies are now stale. Saved terminal receipts remain available for exact replay.
