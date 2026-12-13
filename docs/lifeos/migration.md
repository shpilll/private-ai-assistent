# Upgrade from 0005_chat to LifeOS core

Run this procedure from the Phase 1 release whose image has Alembic head `0006_lifeos_core`. Startup migrates to the selected image's head. Once Phase 1 is verified, use the [Phase 2 backup and upgrade runbook](migration-phase2.md) before starting a Phase 2 image against that installation.

Revision `0006_lifeos_core` runs in a PostgreSQL transaction. Existing category IDs, titles and links stay intact. All existing categories receive priority 3, autonomy L0 and active status. An exact title match with one or more existing categories skips that seed entirely. Both duplicate rows retain their IDs and conservative defaults. A missing seed title creates a new area with its specified policy. The Alembic revision records completion, so subsequent starts preserve edits, renames and deletions. Legacy tasks keep date-only deadlines and unknown timestamps. Their source is `legacy_unknown`. New direct entries default to `owner_direct`.

## Backup and rehearsal

Use PowerShell in the deployment directory. Set `$project` to the verified source Compose project and `$backupDir` to a private, backed-up directory. Preserve the 0005 checkout and its deployment configuration.

Before stopping any writers, use a password manager to create and store a new URL-safe owner token from 32 random bytes. Set `LIFEOS_OWNER_TOKEN` in the deployment's existing `.env` using a private editor. If the deployment has no `.env`, create a private one and retain the existing deployment settings. Keep the token out of command history, URLs and logs. Use the LifeOS candidate `compose.yaml` for the following preflight while the 0005 services are still running. In this PowerShell session, clear any shell override so Compose uses the deployment `.env`. The resolved configuration stays in memory because it contains secrets.

```powershell
Remove-Item Env:LIFEOS_OWNER_TOKEN -ErrorAction SilentlyContinue
$resolvedConfig = docker compose -p $project config --format json
if ($LASTEXITCODE -ne 0) { throw 'Cannot resolve the LifeOS Compose configuration' }
$hasOwnerToken = -not [string]::IsNullOrWhiteSpace(($resolvedConfig | ConvertFrom-Json).services.api.environment.LIFEOS_OWNER_TOKEN)
Remove-Variable resolvedConfig
if (-not $hasOwnerToken) { throw 'Set LIFEOS_OWNER_TOKEN in the deployment .env before continuing' }
```

Before building the candidate, capture the running API image under a unique rollback tag and save it alongside the database backup. Stop writers, including external database clients, before taking the final backup. Check each command's exit status before proceeding. Keep writers stopped through cutover if this dump will be the rollback point.

```powershell
docker compose -p $project ps
$stamp = [guid]::NewGuid().ToString('N')
$apiContainer = docker compose -p $project ps -q api
if ($LASTEXITCODE -ne 0 -or -not $apiContainer) { throw 'Running API container required' }
$oldImageId = docker inspect --format '{{.Image}}' $apiContainer
if ($LASTEXITCODE -ne 0) { throw 'Cannot identify running image' }
$rollbackImage = "lifeos-rollback:$stamp"
docker image tag $oldImageId $rollbackImage
if ($LASTEXITCODE -ne 0) { throw 'Cannot preserve image' }
$oldHead = docker run --rm --pull never --network none $rollbackImage alembic heads
if ($LASTEXITCODE -ne 0 -or "$oldHead".Trim() -ne '0005_chat (head)') { throw 'Expected 0005 image' }
docker image save --output (Join-Path $backupDir "lifeos-$stamp-image.tar") $rollbackImage
if ($LASTEXITCODE -ne 0) { throw 'Image backup failed' }
@{ image = $rollbackImage; id = $oldImageId } | ConvertTo-Json | Set-Content (Join-Path $backupDir "lifeos-$stamp-image.json")
docker compose -p $project stop api indexer
$dbContainer = docker compose -p $project ps -q db
$archive = Join-Path $backupDir "lifeos-$stamp.dump"
docker compose -p $project exec -T db sh -ec 'umask 077; pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB" -f "$1"; pg_restore -l "$1" >/dev/null' sh "/tmp/$stamp.dump"
docker cp "${dbContainer}:/tmp/$stamp.dump" $archive
Get-FileHash $archive -Algorithm SHA256
```

Restore the archive into a **new empty database** on a separate pgvector PostgreSQL 16 Compose stack with a separate volume. Use a fresh project name, an available loopback API port and disposable credentials. Supply the candidate application image/build context. Do not mount the source volume. In these commands `$lab` identifies that isolated project.

```powershell
docker compose -p $lab up -d --wait db
$labDb = docker compose -p $lab ps -q db
docker cp $archive "${labDb}:/tmp/$stamp.dump"
$copy = "restore_$stamp"
docker compose -p $lab exec -T db sh -ec 'createdb -U "$POSTGRES_USER" "$1"; pg_restore --exit-on-error --single-transaction --no-owner -U "$POSTGRES_USER" -d "$1" "$2"' sh $copy "/tmp/$stamp.dump"
docker compose -p $lab run --rm --build --no-deps -e "POSTGRES_DB=$copy" api alembic current
```

Verify the restored revision is `0005_chat`. Compare counts from the following query before and after the rehearsal. Also compare representative IDs, linked tasks, date-only deadlines and index profiles against the source in a private session. Avoid printing chat or document bodies into shared logs.

```powershell
$counts = "SELECT (SELECT count(*) FROM tasks) AS tasks,(SELECT count(*) FROM notes) AS notes,(SELECT count(*) FROM documents) AS documents,(SELECT count(*) FROM chunks) AS chunks,(SELECT count(*) FROM chat_turns) AS turns"
docker compose -p $lab exec -T db sh -ec 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1" -c "$2"' sh $copy $counts
docker compose -p $lab run --rm --no-deps -e "POSTGRES_DB=$copy" api alembic upgrade 0006_lifeos_core
docker compose -p $lab run --rm --no-deps -e "POSTGRES_DB=$copy" api alembic current
docker compose -p $lab exec -T db sh -ec 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$1" -c "$2"' sh $copy $counts
```

## Upgrade and rollback

After a verified rehearsal, build the candidate image on the intended source project and apply the revision with the writers stopped.

```powershell
docker compose -p $project build api
docker compose -p $project run --rm --no-deps api alembic upgrade 0006_lifeos_core
docker compose -p $project run --rm --no-deps api alembic current
docker compose -p $project up -d --wait api indexer
```

After startup, verify that the categories endpoint rejects a request without credentials with HTTP 401.

```powershell
$apiAddress = docker compose -p $project port api 8000
if ($LASTEXITCODE -ne 0 -or -not $apiAddress) { throw 'Cannot locate the published API port' }
$categoriesUrl = "http://$apiAddress/api/categories"
$anonymousStatus = curl.exe --disable --noproxy '*' --silent --show-error --output NUL --write-out '%{http_code}' $categoriesUrl
if ($LASTEXITCODE -ne 0 -or $anonymousStatus -ne '401') { throw 'Expected HTTP 401 for a request without owner credentials' }
```

Open the address in `$categoriesUrl` in a private browser window. At the sign-in prompt, enter `owner` as the username and the token from the deployment `.env` as the password. Verify the category list loads before you resume external writers.

The downgrade refuses to discard LifeOS fields, edits and history. For rollback, stop writers again and retain the upgraded database for reconciliation of any writes since the backup. Restore the verified archive into another fresh database using the `createdb` and `pg_restore` commands above on the intended recovery server. Verify its revision and counts with the preserved 0005 application. For a recovered database on the original project's DB service, run the following from the preserved checkout with its deployment configuration. The explicit override selects the saved image for both services because the candidate build replaces the project's normal image tag.

```powershell
$env:POSTGRES_DB = $copy
$savedImage = Get-Content (Join-Path $backupDir "lifeos-$stamp-image.json") | ConvertFrom-Json
docker image load --input (Join-Path $backupDir "lifeos-$stamp-image.tar")
if ($LASTEXITCODE -ne 0) { throw 'Image restore failed' }
$rollbackImage = $savedImage.image
$actualId = docker image inspect --format '{{.Id}}' $rollbackImage
if ($LASTEXITCODE -ne 0 -or $actualId -ne $savedImage.id) { throw 'Rollback image differs from backup' }
$oldHead = docker run --rm --pull never --network none $rollbackImage alembic heads
if ($LASTEXITCODE -ne 0 -or "$oldHead".Trim() -ne '0005_chat (head)') { throw 'Expected 0005 image' }
$rollbackOverride = Join-Path $backupDir "lifeos-$stamp-compose.json"
@{ services = @{ api = @{ image = $rollbackImage; pull_policy = 'never' }; indexer = @{ image = $rollbackImage; pull_policy = 'never' } } } | ConvertTo-Json -Depth 4 | Set-Content $rollbackOverride
$rollbackArgs = @('-p', $project, '-f', 'compose.yaml', '-f', $rollbackOverride)
$selectedImages = docker compose @rollbackArgs config --images
if ($LASTEXITCODE -ne 0 -or @($selectedImages | Where-Object { $_ -eq $rollbackImage }).Count -ne 2) { throw 'Both services must select the rollback image' }
$restoredRevision = docker compose @rollbackArgs run --rm --no-deps --pull never api alembic current
if ($LASTEXITCODE -ne 0 -or "$restoredRevision".Trim() -ne '0005_chat (head)') { throw 'Expected restored 0005 database' }
docker compose @rollbackArgs up -d --no-deps --no-build --pull never --force-recreate api indexer
if ($LASTEXITCODE -ne 0) { throw 'Rollback startup failed' }
```

Persist the verified recovered database name and use the same override and startup flags on subsequent restarts. Keep the saved image archive, image identity, override and preserved checkout with the recovery records. Protect the backup and temporary dump files as personal data.
