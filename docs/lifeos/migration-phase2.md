# Upgrade LifeOS from `0006_lifeos_core` to `0009_proposal_snapshot`

**Complete the backup and isolated restore rehearsal before starting the candidate against an existing installation.** The API runs `alembic upgrade head` during normal startup. If your installation is still on `0005_chat`, use the [Phase 1 runbook](migration.md) with the Phase 1 release first. A fresh installation can use the [README startup instructions](../../README.md).

`0007_operation_audit` adds audit storage and extends the task source constraint. `0008_proposals` adds proposals and request receipts. `0009_proposal_snapshot` binds new proposals to their full immutable snapshot. The upgrades preserve Phase 1 IDs and links, policy settings, task versions and history, notes and documents, vector embeddings and indexing profiles, saved conversations and turns, and stored legacy confirmation rows.

Legacy deletion confirmations still use the captured PostgreSQL `xmin` of the task. An in-place upgrade preserves those rows and their normal expiry and version checks. Logical dump and restore assign new transaction IDs to restored rows, so a saved legacy confirmation may fail with 409 even when the task fields look identical. Leave the stored version untouched. For a deletion after restore, review the current task and use an explicit owner decision through the [strong `If-Match` CRUD path](core.md#explicit-confirmation-compatibility-change).

For unreleased `0008_proposals` preview installations, take a matching backup and preserve the matching `0008` image before upgrading to `0009`. Earlier pending proposals lack a verified snapshot digest. Approving one returns 409 and saves `conflict`. An owner can reject an unexpired pending proposal before any approval attempt. Saved terminal decisions and exact submission replays still work. A Phase 1 installation has no proposal rows.

## 1. Check the source and take the backup

The commands use PowerShell 7. Set `$project` to the verified running Compose project, `$sourceDir` and `$candidateDir` to the Phase 1 and Phase 2 checkouts, `$sourceEnv` to the private deployment `.env`, and `$backupDir` to an existing private backup directory. Use the existing Compose overrides if your installation uses any. Work in a fresh shell and check for shell overrides of database settings or the API port before proceeding. Keep the existing deployment configuration with the backup.

Confirm that the owner can still sign in to the source with username `owner` and the stored `LIFEOS_OWNER_TOKEN` as password. Keep this value in the deployment `.env` and the password manager. The candidate must resolve the intended owner credential before it starts. The following check keeps the resolved configuration in memory.

```powershell
function Invoke-ComposeStep {
    docker compose @args
    if ($LASTEXITCODE -ne 0) { throw 'Compose step failed. Stop and inspect the error.' }
}

Remove-Item Env:LIFEOS_OWNER_TOKEN -ErrorAction SilentlyContinue
$source = @('-p', $project, '--env-file', $sourceEnv, '-f', (Join-Path $sourceDir 'compose.yaml'))
$candidate = @('-p', $project, '--env-file', $sourceEnv, '-f', (Join-Path $candidateDir 'compose.yaml'))
$counts = 'SELECT (SELECT count(*) FROM categories), (SELECT count(*) FROM goals), (SELECT count(*) FROM projects), (SELECT count(*) FROM tasks), (SELECT count(*) FROM task_status_history), (SELECT count(*) FROM notes), (SELECT count(*) FROM documents), (SELECT count(*) FROM chunks), (SELECT count(*) FROM conversations), (SELECT count(*) FROM chat_turns), (SELECT count(*) FROM pending_deletions)'
```

Check the candidate's effective owner credential and preserve the running Phase 1 API image.

```powershell
$config = Invoke-ComposeStep @candidate config --format json | Out-String | ConvertFrom-Json
$hasOwnerToken = -not [string]::IsNullOrWhiteSpace($config.services.api.environment.LIFEOS_OWNER_TOKEN)
Remove-Variable config
if (-not $hasOwnerToken) { throw 'Set the owner credential in the deployment env file.' }

Invoke-ComposeStep @source ps
$sourceRevision = Invoke-ComposeStep @source exec -T api alembic current | Out-String
if ($sourceRevision.Trim() -ne '0006_lifeos_core (head)') { throw 'Expected the running Phase 1 database.' }
$stamp = [guid]::NewGuid().ToString('N')
$apiContainer = Invoke-ComposeStep @source ps -q api
if (-not $apiContainer) { throw 'Expected a running source API container.' }
$imageId = docker inspect --format '{{.Image}}' $apiContainer
if ($LASTEXITCODE -ne 0) { throw 'Could not identify the running API image.' }
$rollbackImage = "lifeos-phase1-rollback:$stamp"
docker image tag $imageId $rollbackImage
if ($LASTEXITCODE -ne 0) { throw 'Could not pin the rollback image.' }
$savedHead = docker run --rm --pull never --network none $rollbackImage alembic heads | Out-String
if ($LASTEXITCODE -ne 0 -or $savedHead.Trim() -ne '0006_lifeos_core (head)') { throw 'Expected the original 0006 image.' }
$imageArchive = Join-Path $backupDir "lifeos-$stamp-image.tar"
docker image save --output $imageArchive $rollbackImage
if ($LASTEXITCODE -ne 0) { throw 'Image backup failed.' }
@{ image = $rollbackImage; id = $imageId } | ConvertTo-Json | Set-Content (Join-Path $backupDir "lifeos-$stamp-image.json")
```

Stop external writers and the app services. Keep writers stopped through cutover so the captured backup remains the rollback point. Before copying the archive, record a private baseline of counts and representative IDs, task links and versions, index profiles and legacy confirmations. The query below prints counts only.

```powershell
Invoke-ComposeStep @source stop api indexer
$countCommand = 'psql -v ON_ERROR_STOP=1 -At -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "$1"'
$sourceCounts = Invoke-ComposeStep @source exec -T db sh -ec $countCommand sh $counts | Out-String
$dbContainer = Invoke-ComposeStep @source ps -q db
$containerDump = "/tmp/lifeos-$stamp.dump"
$archive = Join-Path $backupDir "lifeos-$stamp.dump"
Invoke-ComposeStep @source exec -T db sh -ec 'umask 077; pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f "$1"; pg_restore -l "$1" >/dev/null' sh $containerDump
docker cp "${dbContainer}:$containerDump" $archive
if ($LASTEXITCODE -ne 0) { throw 'Database backup copy failed.' }
$backupHash = (Get-FileHash $archive -Algorithm SHA256).Hash
$backupHash | Set-Content "$archive.sha256"
$sourceCounts.Trim() | Set-Content "$archive.counts"
```

## 2. Restore and rehearse in isolation

Set `$lab` to a new Compose project name and `$labEnv` to a private, disposable env file. Use a fresh PostgreSQL 16 pgvector volume, lab-only DB credentials, a different loopback API port, and a disposable owner token. Keep `OPENROUTER_API_KEY` empty in the lab so restored content stays local. Compose initializes an empty database from the lab env file. Confirm that the lab points to the new volume and that its API port differs from the source.

```powershell
if ($lab -eq $project) { throw 'Choose a separate rehearsal project.' }
$labCompose = @('-p', $lab, '--env-file', $labEnv, '-f', (Join-Path $candidateDir 'compose.yaml'))
$labConfig = Invoke-ComposeStep @labCompose config --format json | Out-String | ConvertFrom-Json
$labCredential = $labConfig.services.api.environment.LIFEOS_OWNER_TOKEN
$hasLabCredential = -not [string]::IsNullOrWhiteSpace($labCredential)
$hasLabProvider = $labConfig.services.api.environment.OPENROUTER_API_KEY -or $labConfig.services.indexer.environment.OPENROUTER_API_KEY
Remove-Variable labConfig, labCredential
if (-not $hasLabCredential -or $hasLabProvider) { throw 'Use a disposable lab owner token and clear the lab provider key.' }
Invoke-ComposeStep @labCompose up -d --wait db
$labDb = Invoke-ComposeStep @labCompose ps -q db
if (-not $labDb -or $labDb -eq $dbContainer) { throw 'Expected a separate rehearsal database container.' }
docker cp $archive "${labDb}:$containerDump"
if ($LASTEXITCODE -ne 0) { throw 'Rehearsal archive copy failed.' }
Invoke-ComposeStep @labCompose exec -T db sh -ec 'pg_restore --exit-on-error --single-transaction --no-owner -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$1"' sh $containerDump
Invoke-ComposeStep @labCompose build api
$restored = Invoke-ComposeStep @labCompose run --rm --no-deps api alembic current | Out-String
if ($restored.Trim() -ne '0006_lifeos_core') { throw 'Expected a restored 0006 database before migration.' }
$before = Invoke-ComposeStep @labCompose exec -T db sh -ec $countCommand sh $counts | Out-String
if ($before.Trim() -ne $sourceCounts.Trim()) { throw 'The restored counts differ from the source.' }
Invoke-ComposeStep @labCompose run --rm --no-deps api alembic upgrade 0009_proposal_snapshot
$rehearsed = Invoke-ComposeStep @labCompose run --rm --no-deps api alembic current | Out-String
if ($rehearsed.Trim() -ne '0009_proposal_snapshot (head)') { throw 'Expected Phase 2 head.' }
$after = Invoke-ComposeStep @labCompose exec -T db sh -ec $countCommand sh $counts | Out-String
if ($after.Trim() -ne $before.Trim()) { throw 'The upgraded counts differ from the restored baseline.' }
Invoke-ComposeStep @labCompose up -d --wait api indexer
```

Verify unauthenticated access to the lab `/api/proposals` returns 401. In a private browser window, sign in with `owner` and the lab password and check `/api/categories` and `/api/proposals`. The latter starts empty after an upgrade from Phase 1. Compare representative linked task IDs, due dates, saved turns and document or note index profiles with the baseline. Verify the pgvector data on the restored copy if the source had indexed records. Keep record content out of shared logs. Record the archive SHA-256, source and destination revisions, image ID, and check results with the backup.

## 3. Upgrade the verified source

After the rehearsal passes, confirm writers are still stopped, the source project and volume are correct, and the archive hash matches the saved hash. Apply the exact revision with a one-off command before bringing up the candidate services.

```powershell
if ((Get-FileHash $archive -Algorithm SHA256).Hash -ne (Get-Content "$archive.sha256")) { throw 'Archive hash changed.' }
Invoke-ComposeStep @candidate build api
Invoke-ComposeStep @candidate run --rm --no-deps api alembic upgrade 0009_proposal_snapshot
$upgraded = Invoke-ComposeStep @candidate run --rm --no-deps api alembic current | Out-String
if ($upgraded.Trim() -ne '0009_proposal_snapshot (head)') { throw 'Expected Phase 2 head.' }
$upgradedCounts = Invoke-ComposeStep @candidate exec -T db sh -ec $countCommand sh $counts | Out-String
if ($upgradedCounts.Trim() -ne $sourceCounts.Trim()) { throw 'The source counts changed unexpectedly.' }
Invoke-ComposeStep @candidate up -d --wait api indexer
$address = Invoke-ComposeStep @candidate port api 8000
$status = curl.exe --disable --noproxy '*' --silent --show-error --output NUL --write-out '%{http_code}' "http://$address/api/proposals"
if ($LASTEXITCODE -ne 0 -or $status -ne '401') { throw 'Expected an anonymous request to return 401.' }
```

Sign in at the published address as `owner` with the deployment password. Check the authenticated categories and proposals endpoints and open a representative task and saved document. Resume external writers after the checks pass.

## 4. Recover with the pinned Phase 1 image

Alembic downgrade refuses to discard proposal, receipt and audit state. For rollback, stop the candidate and external writers. Retain the upgraded database for reconciliation of activity since the backup. Verify the saved archive hash, restore the archive into a new empty database, and verify its `0006` revision and baseline data. Use the preserved checkout and the image captured before the candidate was built. The following example restores onto the original DB service under a new database name, leaving the upgraded database available.

In the original shell, keep the `$stamp` for the selected backup. In a fresh shell, restore the deployment path and project variables from step 1, run only its first PowerShell block, and set `$stamp` to the identifier in `lifeos-<stamp>.dump`. The recovery commands load the corresponding private counts and image metadata and locate the currently running source DB container.

```powershell
$archive = Join-Path $backupDir "lifeos-$stamp.dump"
$imageArchive = Join-Path $backupDir "lifeos-$stamp-image.tar"
$containerDump = "/tmp/lifeos-$stamp.dump"
$sourceCounts = Get-Content -Raw -ErrorAction Stop "$archive.counts"
Invoke-ComposeStep @candidate stop api indexer
if ((Get-FileHash $archive -Algorithm SHA256).Hash -ne (Get-Content "$archive.sha256")) { throw 'Archive hash changed.' }
$dbContainer = Invoke-ComposeStep @source ps -q db
if (-not $dbContainer) { throw 'Expected a running source database container.' }
docker cp $archive "${dbContainer}:$containerDump"
if ($LASTEXITCODE -ne 0) { throw 'Recovery archive copy failed.' }
$recoveredDb = "recover_$stamp"
Invoke-ComposeStep @source exec -T db sh -ec 'createdb -U "$POSTGRES_USER" "$1"; pg_restore --exit-on-error --single-transaction --no-owner -U "$POSTGRES_USER" -d "$1" "$2"' sh $recoveredDb $containerDump
$recoveryCounts = Invoke-ComposeStep @source exec -T db sh -ec 'psql -v ON_ERROR_STOP=1 -At -U "$POSTGRES_USER" -d "$1" -c "$2"' sh $recoveredDb $counts | Out-String
if ($recoveryCounts.Trim() -ne $sourceCounts.Trim()) { throw 'Recovery counts differ from the backup baseline.' }

$saved = Get-Content (Join-Path $backupDir "lifeos-$stamp-image.json") | ConvertFrom-Json
docker image load --input $imageArchive
if ($LASTEXITCODE -ne 0) { throw 'Image restore failed.' }
$actualId = docker image inspect --format '{{.Id}}' $saved.image
if ($LASTEXITCODE -ne 0 -or $actualId -ne $saved.id) { throw 'Rollback image differs from the saved identity.' }
$env:POSTGRES_DB = $recoveredDb
$override = Join-Path $backupDir "lifeos-$stamp-compose.json"
@{ services = @{ api = @{ image = $saved.image; pull_policy = 'never' }; indexer = @{ image = $saved.image; pull_policy = 'never' } } } | ConvertTo-Json -Depth 4 | Set-Content $override
$rollback = $source + @('-f', $override)
$selected = Invoke-ComposeStep @rollback config --images
if (@($selected | Where-Object { $_ -eq $saved.image }).Count -ne 2) { throw 'Both app services must select the pinned image.' }
$recovered = Invoke-ComposeStep @rollback run --rm --no-deps --pull never api alembic current | Out-String
if ($recovered.Trim() -ne '0006_lifeos_core (head)') { throw 'Expected the original revision on the recovered database.' }
Invoke-ComposeStep @rollback up -d --wait --no-deps --no-build --pull never --force-recreate api indexer
```

Confirm anonymous access still returns 401 and the owner can sign in and read the recovered records. Persist the recovered DB name in the private configuration and keep using the saved image override for restarts. Store the archive, hash, saved image and identity, configuration and verification records privately. Treat temporary dump copies and the rehearsal volume as personal data.
