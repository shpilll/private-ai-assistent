# Upgrade LifeOS from `0015_owner_action_proposals` to `0018_learning_records`

The API applies Alembic migrations during startup. Keep the currently running Phase 4 image and rehearse a restore before starting the candidate against the deployment database. For a fresh installation use the [README](../../README.md). For an earlier revision, follow the previous runbooks in order through [Phase 4](migration-phase4.md).

The new revisions add the activity ledger and timers (`0016_activity_tracker`), learning roadmaps and topics (`0017_learning_tracker`), and explicit learning records (`0018_learning_records`). Existing tasks, policies, plans, links, knowledge, indexed vectors, archived chats, decisions, receipts and audit rows are retained. The [Phase 5 contract](phase5.md) describes the owner tracker APIs and opt-in assistant behavior.

A logical restore assigns new PostgreSQL transaction IDs. Previously issued row-version tokens, pending deletion confirmations and dependency seals can become stale. Keep the saved confirmation and proposal rows intact. Read current versions and submit new requests where needed. Exact replays of saved submissions and terminal decisions retain their historical results. Outstanding proposals still have their original expiry.

## 1. Set up PowerShell 7

Use the running Phase 4 Compose project name in `$project`, the absolute repository path in `$repoDir`, the private deployment env file in `$sourceEnv`, and an existing private backup directory in `$backupDir`. Keep the effective Compose configuration and its private env file with the backup. One checkout suffices because the Phase 5 Compose file can run both images. If the deployment uses Compose overrides, include equivalent files in the deployment argument array and the lab array where applicable. In a fresh shell confirm any environment overrides point to the intended deployment. The following commands assume the standard Compose database service and loopback API mapping.

Run each block in order in the same shell and stop the runbook on any error. Keep exclusive control of the lab and recovery targets through each restore. Keep the root `.env` untouched and pass the deployment, lab and recovery arguments explicitly. The setup makes PowerShell errors terminating for these commands.

```powershell
$ErrorActionPreference = 'Stop'

function Invoke-DockerStep {
    docker @args
    if ($LASTEXITCODE -ne 0) { throw 'Docker command failed. Inspect its output before continuing.' }
}

function Invoke-ComposeStep {
    Invoke-DockerStep compose @args
}

function Invoke-LifeOSQuery([string]$container, [string]$database, [string]$query) {
    $result = Invoke-DockerStep exec $container sh -ec `
        'psql -v ON_ERROR_STOP=1 -At -U "$POSTGRES_USER" -d "$1" -c "$2"' sh $database $query
    ($result | Out-String).Trim()
}

function Assert-LifeOSDatabaseConnection(
    [string[]]$compose, [string]$container, [string]$database, [switch]$Running
) {
    $query = "SELECT current_database() || '|' || current_setting('port') || '|' || extract(epoch from pg_postmaster_start_time())::text"
    $expected = Invoke-LifeOSQuery $container $database $query
    $code = 'import sys; from app.db.database import make_engine; engine = make_engine(); print(engine.connect().exec_driver_sql(sys.argv[1]).scalar_one())'
    foreach ($service in @('api', 'indexer')) {
        $actual = if ($Running) {
            Invoke-ComposeStep @compose exec -T $service python -c $code $query | Out-String
        } else {
            Invoke-ComposeStep @compose run --rm --no-deps --pull never -T --entrypoint python `
                $service -c $code $query | Out-String
        }
        if ($actual.Trim() -cne $expected) {
            throw "$service must connect to the verified PostgreSQL instance and database."
        }
    }
}

function Assert-LifeOSBackupHash([string]$path) {
    $expected = ([string](Get-Content -LiteralPath "$path.sha256" -Raw -ErrorAction Stop)).Trim()
    if ($expected -notmatch '^[0-9a-f]{64}$') { throw 'Expected a single SHA-256 digest in the backup checksum file.' }
    $actual = (Get-FileHash -LiteralPath $path -Algorithm SHA256 -ErrorAction Stop).Hash
    if ($actual -ne $expected) { throw 'Database backup hash changed.' }
}

function Restore-LifeOSBackup([string[]]$compose, [string]$database, [string]$container) {
    Assert-LifeOSBackupHash $archive
    if ((Invoke-ComposeStep @compose ps -q db) -cne $container) {
        throw 'The restore target must be the verified Compose database container.'
    }
    if ((Invoke-LifeOSQuery $container $database "SELECT count(*) FROM pg_class WHERE relnamespace = 'public'::regnamespace") -cne '0') {
        throw 'The restore target must be empty.'
    }
    Invoke-DockerStep cp $archive "${container}:$containerDump"
    $copyHash = Invoke-DockerStep exec $container sha256sum $containerDump
    if (($copyHash -split '\s+')[0] -ine (Get-Content -LiteralPath "$archive.sha256" -Raw).Trim()) {
        throw 'Copied archive checksum differs from the verified backup.'
    }
    Invoke-ComposeStep @compose exec -T db sh -ec `
        'pg_restore --exit-on-error --single-transaction --no-owner -U "$POSTGRES_USER" -d "$1" "$2"' `
        sh $database $containerDump
}

function Assert-LifeOSDatabaseTarget($config, [string]$database, [string]$hostname) {
    foreach ($service in @($config.services.api, $config.services.indexer)) {
        if ($service.environment.POSTGRES_DB -cne $database -or $service.environment.POSTGRES_HOST -cne $hostname) {
            throw 'Both API and indexer must resolve the verified database and host.'
        }
    }
}

function Assert-LifeOSSourceTarget {
    $config = Invoke-ComposeStep @candidate config --format json | Out-String | ConvertFrom-Json
    Assert-LifeOSDatabaseTarget $config $sourceDb $sourceHost
    if ($config.services.api.environment.LIFEOS_OWNER_TOKEN -cne $owner.GetNetworkCredential().Password) {
        throw 'The candidate must resolve the verified owner credential.'
    }
}

function Get-LifeOSRollbackImage([string]$dump, [string]$tar, [string]$backupStamp) {
    $record = Get-Content -LiteralPath "$dump.image.json" -Raw | ConvertFrom-Json
    if ($record.image -cne "lifeos-phase4-rollback:${backupStamp}" -or
        $record.id -cnotmatch '^sha256:[0-9a-f]{64}$' -or
        $record.tar_sha256 -cnotmatch '^[0-9a-fA-F]{64}$') {
        throw 'Expected the recorded rollback image tag, ID and archive checksum.'
    }
    if (!(Test-Path -LiteralPath $tar -PathType Leaf)) { throw 'The recorded rollback image archive is missing.' }
    $actual = (Get-FileHash -LiteralPath $tar -Algorithm SHA256 -ErrorAction Stop).Hash
    if ($actual -ine $record.tar_sha256) { throw 'Rollback image archive hash changed.' }
    $record
}

function Assert-LifeOSSelectedImage([string[]]$compose, [string]$tag, [string]$id) {
    $selected = Invoke-ComposeStep @compose config --format json | Out-String | ConvertFrom-Json
    foreach ($service in @($selected.services.api, $selected.services.indexer)) {
        if ($service.image -cne $tag -or
            (Invoke-DockerStep image inspect --format '{{.Id}}' $service.image) -cne $id) {
            throw 'Both app services must select the recorded image ID.'
        }
    }
}

function Assert-LifeOSCandidateHead([string]$id) {
    $heads = Invoke-DockerStep run --rm --network none --pull never $id alembic heads | Out-String
    if ($heads.Trim() -cne '0018_learning_records (head)') {
        throw 'Expected a single 0018_learning_records (head) in the selected candidate API image.'
    }
}

function Test-LifeOSOwner([string[]]$compose, [pscredential]$credential, [string]$path) {
    $address = Invoke-ComposeStep @compose port api 8000
    $uri = "http://$address$path"
    $guest = Invoke-WebRequest -Uri $uri -NoProxy -SkipHttpErrorCheck
    if ($guest.StatusCode -ne 401) { throw "Expected anonymous $path to return 401." }
    $ownerPage = Invoke-WebRequest -Uri $uri -NoProxy -Authentication Basic -Credential $credential `
        -AllowUnencryptedAuthentication
    if ($ownerPage.StatusCode -ne 200) { throw "Expected owner $path to return 200." }
}

$source = @('-p', $project, '--env-file', $sourceEnv, '-f', (Join-Path $repoDir 'compose.yaml'))
$candidate = $source
$revisionQuery = 'SELECT version_num FROM alembic_version'
$counts = @'
SELECT (SELECT count(*) FROM categories), (SELECT count(*) FROM goals), (SELECT count(*) FROM projects),
       (SELECT count(*) FROM tasks), (SELECT count(*) FROM task_status_history),
       (SELECT count(*) FROM notes), (SELECT count(*) FROM documents), (SELECT count(*) FROM chunks),
       (SELECT count(*) FROM chunks WHERE vector_dims(embedding) = 1536),
       (SELECT count(*) FROM conversations), (SELECT count(*) FROM chat_turns),
       (SELECT count(*) FROM pending_deletions), (SELECT count(*) FROM operation_audit),
       (SELECT count(*) FROM proposals), (SELECT count(*) FROM workflow_receipts),
       (SELECT count(*) FROM daily_plans), (SELECT count(*) FROM scheduling_settings),
       (SELECT count(*) FROM scheduling_events), (SELECT count(*) FROM scheduling_availability),
       (SELECT count(*) FROM agent_command_receipts), (SELECT count(*) FROM explicit_memory)
'@
```

## 2. Pin the running image and back up the source

Check owner access while the source is up. Confirm the source API image and the database are both at `0015`. Save the exact running image before any candidate build can replace its Compose tag.

```powershell
$owner = Get-Credential -UserName owner -Message 'Source LifeOS owner password'
Test-LifeOSOwner $source $owner '/api/proposals'
$sourceRevision = Invoke-ComposeStep @source exec -T api alembic current | Out-String
if ($sourceRevision.Trim() -ne '0015_owner_action_proposals (head)') { throw 'Expected the running Phase 4 database.' }
$sourceDb = Invoke-ComposeStep @source exec -T api printenv POSTGRES_DB
$sourceHost = Invoke-ComposeStep @source exec -T api printenv POSTGRES_HOST
if ((Invoke-ComposeStep @source exec -T indexer printenv POSTGRES_DB) -cne $sourceDb -or
    (Invoke-ComposeStep @source exec -T indexer printenv POSTGRES_HOST) -cne $sourceHost) {
    throw 'The running indexer must use the same source database as the API.'
}
$sourceDbContainer = Invoke-ComposeStep @source ps -q db
$apiContainer = Invoke-ComposeStep @source ps -q api
$indexerContainer = Invoke-ComposeStep @source ps -q indexer
if (-not $sourceDb -or $sourceHost -cne 'db' -or -not $sourceDbContainer -or -not $apiContainer -or -not $indexerContainer) {
    throw 'Expected the running API to use the Compose database service alongside the indexer.'
}
if ((Invoke-LifeOSQuery $sourceDbContainer $sourceDb $revisionQuery) -ne '0015_owner_action_proposals') {
    throw 'Expected 0015 in the recorded source database.'
}
Assert-LifeOSDatabaseConnection $source $sourceDbContainer $sourceDb -Running
Assert-LifeOSSourceTarget

$stamp = [guid]::NewGuid().ToString('N')
$archive = Join-Path $backupDir "lifeos-$stamp.dump"
$containerDump = "/tmp/lifeos-$stamp.dump"
$imageArchive = Join-Path $backupDir "lifeos-$stamp-image.tar"
$rollbackImage = "lifeos-phase4-rollback:${stamp}"
$imageId = Invoke-DockerStep inspect --format '{{.Image}}' $apiContainer
$indexerImage = Invoke-DockerStep inspect --format '{{.Image}}' $indexerContainer
if ($indexerImage -ne $imageId) { throw 'Expected the running API and indexer to share the Phase 4 image.' }
Invoke-DockerStep image tag $imageId $rollbackImage
$pinnedHead = Invoke-DockerStep run --rm --network none --pull never $rollbackImage alembic heads | Out-String
if ($pinnedHead.Trim() -ne '0015_owner_action_proposals (head)') { throw 'The pinned image must be Phase 4.' }
Invoke-DockerStep image save --output $imageArchive $rollbackImage
$rollbackHash = (Get-FileHash -LiteralPath $imageArchive -Algorithm SHA256).Hash
@{ image = $rollbackImage; id = $imageId; tar_sha256 = $rollbackHash } |
    ConvertTo-Json | Set-Content "$archive.image.json"
```

Stop external writers and both app services. Keep writes paused through cutover. Privately record representative task links, versions and deadlines, customized areas, content and index profiles, and a saved proposal with its receipt and audit. Use those records to check the restore alongside the counts.

```powershell
Invoke-ComposeStep @source stop api indexer
$baselineCounts = Invoke-LifeOSQuery $sourceDbContainer $sourceDb $counts
Invoke-ComposeStep @source exec -T db sh -ec `
    'umask 077; pg_dump -Fc -U "$POSTGRES_USER" -d "$1" -f "$2"; pg_restore -l "$2" >/dev/null' `
    sh $sourceDb $containerDump
Invoke-DockerStep cp "${sourceDbContainer}:$containerDump" $archive
(Get-FileHash $archive -Algorithm SHA256).Hash | Set-Content "$archive.sha256"
@{ project = $project; container = $sourceDbContainer; database = $sourceDb; host = $sourceHost } |
    ConvertTo-Json | Set-Content "$archive.source.json"
$baselineCounts | Set-Content "$archive.counts"
```

## 3. Restore and upgrade a separate lab

Set `$lab` to a new Compose project name beginning with `lifeos-phase5-lab-` and `$labEnv` to its private env file. Use a disposable owner token, lab-only database credentials, an empty provider key, and a separate loopback port. `API_PORT=0` lets Docker select a free port. Use the candidate Compose file with a new pgvector volume. Shell environment variables override env-file values, so verify effective settings before starting.

Build the candidate once. Record its exact local image ID and pin it with a unique tag and Compose override. Use the same image and override in the lab and at cutover. Keep the candidate image available locally until cutover is complete. Keep exclusive control of the pinned tag and override while applying the migration and starting services.

```powershell
if ($lab -cnotmatch '^lifeos-phase5-lab-[a-z0-9][a-z0-9-]*$' -or $lab -eq $project) {
    throw 'Select a fresh disposable lifeos-phase5-lab-* project.'
}
$labCompose = @('-p', $lab, '--env-file', $labEnv, '-f', (Join-Path $repoDir 'compose.yaml'))
$labConfig = Invoke-ComposeStep @labCompose config --format json | Out-String | ConvertFrom-Json
$labOwner = Get-Credential -UserName owner -Message 'Disposable lab owner password'
$labDb = $labConfig.services.db.environment.POSTGRES_DB
$labVolume = $labConfig.volumes.postgres_data.name
if ([string]::IsNullOrWhiteSpace($labDb)) { throw 'Set the lab database name.' }
Assert-LifeOSDatabaseTarget $labConfig $labDb 'db'
if (@($labConfig.services.api.ports).Count -ne 1 -or $labConfig.services.api.ports[0].host_ip -cne '127.0.0.1') {
    throw 'Expected a loopback-only lab API.'
}
if ([string]::IsNullOrWhiteSpace($labVolume) -or $labConfig.volumes.postgres_data.external -or
    ($labVolume -in (Invoke-DockerStep volume ls --format '{{.Name}}')) -or
    (Invoke-ComposeStep @labCompose ps --all -q db)) {
    throw 'The lab database must start with a new volume and container.'
}
if ($labConfig.services.api.environment.OPENROUTER_API_KEY -or
    $labConfig.services.indexer.environment.OPENROUTER_API_KEY -or
    [string]::IsNullOrWhiteSpace($labConfig.services.api.environment.LIFEOS_OWNER_TOKEN) -or
    $labConfig.services.api.environment.LIFEOS_OWNER_TOKEN -ceq $owner.GetNetworkCredential().Password -or
    $labConfig.services.api.environment.LIFEOS_OWNER_TOKEN -cne $labOwner.GetNetworkCredential().Password) {
    throw 'Use an empty provider key and the verified disposable lab credential.'
}
Remove-Variable labConfig

Invoke-ComposeStep @labCompose up -d --wait db
$labContainer = Invoke-ComposeStep @labCompose ps -q db
if (-not $labContainer -or $labContainer -eq $sourceDbContainer) { throw 'Expected a separate lab DB container.' }
Invoke-ComposeStep @labCompose build api
$built = Invoke-ComposeStep @labCompose config --format json | Out-String | ConvertFrom-Json
$candidateId = Invoke-DockerStep image inspect --format '{{.Id}}' $built.services.api.image
Remove-Variable built
$candidateTag = "lifeos-phase5-candidate:${stamp}"
Invoke-DockerStep image tag $candidateId $candidateTag
$candidateOverride = Join-Path $backupDir "lifeos-$stamp-candidate-compose.json"
@{ services = @{
    api = @{ image = $candidateTag; pull_policy = 'never' }
    indexer = @{ image = $candidateTag; pull_policy = 'never' }
} } | ConvertTo-Json -Depth 6 | Set-Content $candidateOverride
@{ image = $candidateTag; id = $candidateId } |
    ConvertTo-Json | Set-Content "$archive.candidate.json"
$labCompose += @('-f', $candidateOverride)
$candidate = $source + @('-f', $candidateOverride)
Assert-LifeOSCandidateHead $candidateId
Assert-LifeOSSelectedImage $labCompose $candidateTag $candidateId
Assert-LifeOSDatabaseConnection $labCompose $labContainer $labDb
Restore-LifeOSBackup $labCompose $labDb $labContainer
if ((Invoke-LifeOSQuery $labContainer $labDb $counts) -ne $baselineCounts) { throw 'Restored counts differ from the source.' }
if ((Invoke-LifeOSQuery $labContainer $labDb $revisionQuery) -ne '0015_owner_action_proposals') {
    throw 'Expected a restored 0015 database before migration.'
}
Assert-LifeOSSelectedImage $labCompose $candidateTag $candidateId
Assert-LifeOSDatabaseConnection $labCompose $labContainer $labDb
Assert-LifeOSSelectedImage $labCompose $candidateTag $candidateId
Invoke-ComposeStep @labCompose run --rm --no-deps --pull never --entrypoint alembic api upgrade 0018_learning_records
if ((Invoke-LifeOSQuery $labContainer $labDb $revisionQuery) -ne '0018_learning_records') {
    throw 'Expected the Phase 5 head after rehearsal.'
}
if ((Invoke-LifeOSQuery $labContainer $labDb $counts) -ne $baselineCounts) { throw 'The upgrade changed the baseline counts.' }
Assert-LifeOSSelectedImage $labCompose $candidateTag $candidateId
Assert-LifeOSDatabaseConnection $labCompose $labContainer $labDb
Assert-LifeOSSelectedImage $labCompose $candidateTag $candidateId
Invoke-ComposeStep @labCompose up -d --wait --no-build --pull never --no-deps api indexer
Test-LifeOSOwner $labCompose $labOwner '/api/proposals'
Test-LifeOSOwner $labCompose $labOwner '/api/schedule/settings'
```

Check the representative records against the private baseline, including saved vectors if present. Replay a recorded approved task proposal in the lab and check its saved `task_id` and unchanged audit count. On the lab only, run the tracker examples in the [Phase 5 contract](phase5.md), stop a timer after restarting the API, and confirm a saved learning record and retry-safe command response. Restart the lab API and verify the same active revision and decision. Check the saved plan decision and original plan content, and replay the recorded plan approval without adding audit rows. Run a structured command on the lab and repeat its original request UUID and actions after restarting the API to verify its durable receipt. With an empty provider key, an explicit mode returns a typed `no_key` error and existing business routes remain usable. If using a dynamically assigned port, read the current address with `Invoke-ComposeStep @labCompose port api 8000` after restart. Record both archive SHA-256 values, source and destination revisions, rehearsed and rollback image IDs, and check results with the backup.

## 4. Upgrade the verified source

Proceed after the isolated rehearsal passes. Reconfirm the writers are paused. Check the saved archive hash, the source container and both app services' effective database settings. Verify the rollback image archive and the only Alembic head in the same candidate image rehearsed in the lab. Keep the pinned override for restarts so both services continue using that image. The read-only probes use each selected service image and its effective PostgreSQL connection, including any `POSTGRES_PORT` override. Run the migration and start the services with the same Compose settings used by the probes. The entrypoint override keeps the probes from starting the application or running migrations. Check the revision directly in the recorded source database before and after the migration.

```powershell
Assert-LifeOSBackupHash $archive
$savedRollback = Get-LifeOSRollbackImage $archive $imageArchive $stamp
if ($savedRollback.id -cne $imageId) { throw 'Rollback metadata differs from the original running image.' }
$rehearsed = Get-Content -LiteralPath "$archive.candidate.json" -Raw | ConvertFrom-Json
if ($rehearsed.image -cne $candidateTag -or $rehearsed.id -cne $candidateId) {
    throw 'Candidate metadata differs from the rehearsed image.'
}
if ((Invoke-ComposeStep @candidate ps -q db) -ne $sourceDbContainer) { throw 'Verify the source DB container.' }
Assert-LifeOSSourceTarget
if ((Invoke-LifeOSQuery $sourceDbContainer $sourceDb $counts) -ne $baselineCounts) { throw 'The source counts changed after backup.' }
if ((Invoke-LifeOSQuery $sourceDbContainer $sourceDb $revisionQuery) -ne '0015_owner_action_proposals') {
    throw 'Expected 0015 immediately before applying the upgrade.'
}
Assert-LifeOSSourceTarget
Assert-LifeOSCandidateHead $candidateId
Assert-LifeOSSelectedImage $candidate $candidateTag $candidateId
Assert-LifeOSDatabaseConnection $candidate $sourceDbContainer $sourceDb
Assert-LifeOSSelectedImage $candidate $candidateTag $candidateId
Invoke-ComposeStep @candidate run --rm --no-deps --pull never --entrypoint alembic api upgrade 0018_learning_records
if ((Invoke-LifeOSQuery $sourceDbContainer $sourceDb $revisionQuery) -ne '0018_learning_records') {
    throw 'Expected the Phase 5 head in the recorded source database.'
}
if ((Invoke-LifeOSQuery $sourceDbContainer $sourceDb $counts) -ne $baselineCounts) { throw 'The upgrade changed the baseline counts.' }
Assert-LifeOSSourceTarget
Assert-LifeOSSelectedImage $candidate $candidateTag $candidateId
Assert-LifeOSDatabaseConnection $candidate $sourceDbContainer $sourceDb
Assert-LifeOSSelectedImage $candidate $candidateTag $candidateId
Invoke-ComposeStep @candidate up -d --wait --no-build --pull never --no-deps api indexer
Test-LifeOSOwner $candidate $owner '/api/proposals'
Test-LifeOSOwner $candidate $owner '/api/schedule/settings'
```

Read representative records in the upgraded installation. Resume normal writes after those checks pass. Choose the owner zone through the [schedule settings](phase3.md) when ready to plan.

## 5. Restore and start the pinned Phase 4 image for rollback

Phase 5 migrations refuse Alembic downgrade and require a pre-upgrade backup for recovery. Stop external writers and the candidate. Use this procedure after a completed cutover or a failed upgrade. Keep the original database at its current revision for reconciliation and diagnosis. Restore into a new empty database, verify its `0015` revision and baseline data, then start the preserved Phase 4 image against that restored database.

In a fresh shell, set the same deployment variables and run section 1. Set `$stamp` to the identifier in the chosen `lifeos-<stamp>.dump`. Run the following in a dedicated shell so its database override cannot affect another operation.

```powershell
if ($stamp -notmatch '^[0-9a-f]{32}$') { throw 'Expected a backup identifier from section 2.' }
$archive = Join-Path $backupDir "lifeos-$stamp.dump"
$imageArchive = Join-Path $backupDir "lifeos-$stamp-image.tar"
$containerDump = "/tmp/lifeos-$stamp.dump"
$baselineCounts = (Get-Content -LiteralPath "$archive.counts" -Raw -ErrorAction Stop).Trim()
Assert-LifeOSBackupHash $archive
$savedSource = Get-Content -LiteralPath "$archive.source.json" -Raw | ConvertFrom-Json
$dbContainer = Invoke-ComposeStep @candidate ps -q db
if (-not $dbContainer -or $savedSource.project -cne $project -or $savedSource.container -cne $dbContainer -or
    $savedSource.host -cne 'db' -or [string]::IsNullOrWhiteSpace($savedSource.database)) {
    throw 'Select the original project and database container for this archive.'
}
$sourceConfig = Invoke-ComposeStep @candidate config --format json | Out-String | ConvertFrom-Json
Assert-LifeOSDatabaseTarget $sourceConfig $savedSource.database 'db'
Remove-Variable sourceConfig
$originalRevision = Invoke-LifeOSQuery $dbContainer $savedSource.database $revisionQuery
if ($originalRevision -cnotin @('0015_owner_action_proposals', '0016_activity_tracker',
                                '0017_learning_tracker', '0018_learning_records')) {
    throw 'Expected a single known Phase 4 or Phase 5 revision in the original database.'
}
$saved = Get-LifeOSRollbackImage $archive $imageArchive $stamp
Invoke-DockerStep image load --input $imageArchive
if ((Invoke-DockerStep image inspect --format '{{.Id}}' $saved.image) -cne $saved.id) {
    throw 'The recovered rollback image ID differs from the original.'
}
$pinnedHead = Invoke-DockerStep run --rm --network none --pull never $saved.image alembic heads | Out-String
if ($pinnedHead.Trim() -cne '0015_owner_action_proposals (head)') { throw 'Expected the exact Phase 4 image head.' }
Invoke-ComposeStep @candidate stop api indexer
$recoveredDb = "recover_$stamp"
if ($recoveredDb -ceq $savedSource.database) { throw 'Recovery requires a new target database.' }
Invoke-ComposeStep @source exec -T db sh -ec 'createdb -T template0 -U "$POSTGRES_USER" "$1"' sh $recoveredDb
Restore-LifeOSBackup $source $recoveredDb $dbContainer
if ((Invoke-LifeOSQuery $dbContainer $recoveredDb $counts) -ne $baselineCounts) { throw 'Recovery counts differ from backup.' }
if ((Invoke-LifeOSQuery $dbContainer $recoveredDb $revisionQuery) -ne '0015_owner_action_proposals') {
    throw 'Expected the original revision in the recovered database.'
}

$override = Join-Path $backupDir "lifeos-$stamp-compose.json"
@{
    services = @{
        api = @{ image = $saved.image; pull_policy = 'never'; environment = @{ POSTGRES_DB = $recoveredDb } }
        indexer = @{ image = $saved.image; pull_policy = 'never'; environment = @{ POSTGRES_DB = $recoveredDb } }
    }
} | ConvertTo-Json -Depth 6 | Set-Content $override
$rollback = $source + @('-f', $override)
$selected = Invoke-ComposeStep @rollback config --format json | Out-String | ConvertFrom-Json
Assert-LifeOSDatabaseTarget $selected $recoveredDb 'db'
Remove-Variable selected
Assert-LifeOSSelectedImage $rollback $saved.image $saved.id
$recovered = Invoke-ComposeStep @rollback run --rm --no-deps --pull never --entrypoint alembic api current | Out-String
if ($recovered.Trim() -ne '0015_owner_action_proposals (head)') { throw 'Expected the original revision on recovery.' }
Assert-LifeOSDatabaseConnection $rollback $dbContainer $recoveredDb
Assert-LifeOSSelectedImage $rollback $saved.image $saved.id
Invoke-ComposeStep @rollback up -d --wait --no-deps --no-build --pull never --force-recreate api indexer
$recoveryOwner = Get-Credential -UserName owner -Message 'Recovered LifeOS owner password'
foreach ($service in @('api', 'indexer')) {
    $container = Invoke-ComposeStep @rollback ps -q $service
    if (-not $container -or (Invoke-DockerStep inspect --format '{{.Image}}' $container) -cne $saved.id) {
        throw 'Recovery must be running the archived image ID.'
    }
}
Assert-LifeOSDatabaseConnection $rollback $dbContainer $recoveredDb -Running
Test-LifeOSOwner $rollback $recoveryOwner '/api/proposals'
Test-LifeOSOwner $rollback $recoveryOwner '/api/categories'
```

Verify representative restored records, including readable archived chats, exact legacy command replay, saved proposal decisions and any 1536-dimensional embeddings. Use the saved override for restarts so both app services keep selecting the recovered DB and pinned image. Keep the recovered database name in that override for subsequent deployment work. The original database remains available for reconciliation of writes made after the backup. Keep the backup, image, identity, configuration, representative record checks and lab storage private.
