# Upgrade LifeOS from `0009_proposal_snapshot` to `0012_plan_proposals`

Rehearse the upgrade and keep a recoverable backup before starting the candidate against the live database. Normal API startup runs `alembic upgrade head`. A fresh installation can follow the [README](../../README.md). Installations on an earlier revision can follow the [Phase 1](migration.md) and [Phase 2](migration-phase2.md) runbooks in order.

`0010_scheduling` adds owner settings, events and availability. `0011_daily_plans` adds durable plan revisions and a one-active-per-date constraint. `0012_plan_proposals` extends the existing proposal and receipt tables for plan approvals. The upgrade retains existing area policy and strategic settings, IDs, links, task status and deadlines, notes, documents, vectors, chats, history, approvals, receipts and the audit. Review the [Phase 3 API contract](phase3.md) before enabling planning.

A logical restore assigns new PostgreSQL transaction IDs to restored rows. Legacy deletion confirmations and pending Phase 2 proposals can fail their stored row-version checks after restore. Keep the saved confirmation and proposal data intact. Review live records and submit a fresh request if necessary. Saved terminal decisions and exact submission replays use their original receipts. A pending proposal still has its original expiry.

## 1. Set up PowerShell 7

Use the running Phase 2 Compose project name in `$project`, the absolute Phase 2 and Phase 3 checkout paths in `$sourceDir` and `$candidateDir`, the private deployment env file in `$sourceEnv`, and an existing private backup directory in `$backupDir`. Keep the old checkout and deployment configuration with the backup. If the deployment uses Compose overrides, include equivalent files in both argument arrays. In a fresh shell confirm any environment overrides point to the intended deployment. The following commands assume the standard Compose database service and loopback API mapping.

Run each block in order in the same shell and stop the runbook on any error. The setup makes PowerShell errors terminating for these commands.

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

function Assert-LifeOSBackupHash([string]$path) {
    $expected = ([string](Get-Content -LiteralPath "$path.sha256" -Raw -ErrorAction Stop)).Trim()
    if ($expected -notmatch '^[0-9a-f]{64}$') { throw 'Expected a single SHA-256 digest in the backup checksum file.' }
    $actual = (Get-FileHash -LiteralPath $path -Algorithm SHA256 -ErrorAction Stop).Hash
    if ($actual -ne $expected) { throw 'Database backup hash changed.' }
}

function Restore-LifeOSBackup([string[]]$compose, [string]$database, [string]$container) {
    Assert-LifeOSBackupHash $archive
    Invoke-DockerStep cp $archive "${container}:$containerDump"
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

function Assert-LifeOSCandidateHead([string[]]$compose, [string]$database, [string]$hostname) {
    $heads = Invoke-ComposeStep @compose run --rm --no-deps --pull never `
        -e "POSTGRES_DB=$database" -e "POSTGRES_HOST=$hostname" api alembic heads | Out-String
    if ($heads.Trim() -cne '0012_plan_proposals (head)') {
        throw 'Expected a single 0012_plan_proposals (head) in the selected candidate API image.'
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

$source = @('-p', $project, '--env-file', $sourceEnv, '-f', (Join-Path $sourceDir 'compose.yaml'))
$candidate = @('-p', $project, '--env-file', $sourceEnv, '-f', (Join-Path $candidateDir 'compose.yaml'))
$revisionQuery = 'SELECT version_num FROM alembic_version'
$counts = @'
SELECT (SELECT count(*) FROM categories), (SELECT count(*) FROM goals), (SELECT count(*) FROM projects),
       (SELECT count(*) FROM tasks), (SELECT count(*) FROM task_status_history),
       (SELECT count(*) FROM notes), (SELECT count(*) FROM documents), (SELECT count(*) FROM chunks),
       (SELECT count(*) FROM chunks WHERE vector_dims(embedding) = 1536),
       (SELECT count(*) FROM conversations), (SELECT count(*) FROM chat_turns),
       (SELECT count(*) FROM pending_deletions), (SELECT count(*) FROM operation_audit),
       (SELECT count(*) FROM proposals), (SELECT count(*) FROM workflow_receipts)
'@
```

## 2. Pin the running image and back up the source

Check owner access while the source is up. Confirm the source API image and the database are both at `0009`. Save the exact running image before any candidate build can replace its Compose tag.

```powershell
$owner = Get-Credential -UserName owner -Message 'Source LifeOS owner password'
Test-LifeOSOwner $source $owner '/api/proposals'
$sourceRevision = Invoke-ComposeStep @source exec -T api alembic current | Out-String
if ($sourceRevision.Trim() -ne '0009_proposal_snapshot (head)') { throw 'Expected the running Phase 2 database.' }
$sourceDb = Invoke-ComposeStep @source exec -T api printenv POSTGRES_DB
$sourceHost = Invoke-ComposeStep @source exec -T api printenv POSTGRES_HOST
$sourceDbContainer = Invoke-ComposeStep @source ps -q db
$apiContainer = Invoke-ComposeStep @source ps -q api
$indexerContainer = Invoke-ComposeStep @source ps -q indexer
if (-not $sourceDb -or $sourceHost -cne 'db' -or -not $sourceDbContainer -or -not $apiContainer -or -not $indexerContainer) {
    throw 'Expected the running API to use the Compose database service alongside the indexer.'
}
if ((Invoke-LifeOSQuery $sourceDbContainer $sourceDb $revisionQuery) -ne '0009_proposal_snapshot') {
    throw 'Expected 0009 in the recorded source database.'
}
Assert-LifeOSSourceTarget

$stamp = [guid]::NewGuid().ToString('N')
$archive = Join-Path $backupDir "lifeos-$stamp.dump"
$containerDump = "/tmp/lifeos-$stamp.dump"
$imageArchive = Join-Path $backupDir "lifeos-$stamp-image.tar"
$rollbackImage = "lifeos-phase2-rollback:${stamp}"
$imageId = Invoke-DockerStep inspect --format '{{.Image}}' $apiContainer
$indexerImage = Invoke-DockerStep inspect --format '{{.Image}}' $indexerContainer
if ($indexerImage -ne $imageId) { throw 'Expected the running API and indexer to share the Phase 2 image.' }
Invoke-DockerStep image tag $imageId $rollbackImage
$pinnedHead = Invoke-DockerStep run --rm --network none --pull never $rollbackImage alembic heads | Out-String
if ($pinnedHead.Trim() -ne '0009_proposal_snapshot (head)') { throw 'The pinned image must be Phase 2.' }
Invoke-DockerStep image save --output $imageArchive $rollbackImage
@{ image = $rollbackImage; id = $imageId } | ConvertTo-Json | Set-Content "$archive.image.json"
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
$baselineCounts | Set-Content "$archive.counts"
```

## 3. Restore and upgrade a separate lab

Set `$lab` to a new Compose project name and `$labEnv` to its private env file. Use a disposable owner token, lab-only database credentials, an empty provider key, and a separate loopback port. `API_PORT=0` lets Docker select a free port. Use the candidate Compose file with a new pgvector volume. Shell environment variables override env-file values, so verify effective settings before starting.

After building the API image, verify that its only Alembic head is `0012_plan_proposals`. Use that local image for the migration and app startup.

```powershell
if ($lab -eq $project) { throw 'The rehearsal needs a separate Compose project.' }
$labCompose = @('-p', $lab, '--env-file', $labEnv, '-f', (Join-Path $candidateDir 'compose.yaml'))
$labConfig = Invoke-ComposeStep @labCompose config --format json | Out-String | ConvertFrom-Json
$labOwner = Get-Credential -UserName owner -Message 'Disposable lab owner password'
$labDb = $labConfig.services.db.environment.POSTGRES_DB
$labVolume = $labConfig.volumes.postgres_data.name
if ([string]::IsNullOrWhiteSpace($labDb)) { throw 'Set the lab database name.' }
Assert-LifeOSDatabaseTarget $labConfig $labDb 'db'
if ([string]::IsNullOrWhiteSpace($labVolume) -or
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
Restore-LifeOSBackup $labCompose $labDb $labContainer
if ((Invoke-LifeOSQuery $labContainer $labDb $counts) -ne $baselineCounts) { throw 'Restored counts differ from the source.' }
Invoke-ComposeStep @labCompose build api
if ((Invoke-LifeOSQuery $labContainer $labDb $revisionQuery) -ne '0009_proposal_snapshot') {
    throw 'Expected a restored 0009 database before migration.'
}
Assert-LifeOSCandidateHead $labCompose $labDb 'db'
Invoke-ComposeStep @labCompose run --rm --no-deps --pull never -e "POSTGRES_DB=$labDb" -e 'POSTGRES_HOST=db' `
    api alembic upgrade 0012_plan_proposals
if ((Invoke-LifeOSQuery $labContainer $labDb $revisionQuery) -ne '0012_plan_proposals') {
    throw 'Expected the Phase 3 head after rehearsal.'
}
if ((Invoke-LifeOSQuery $labContainer $labDb $counts) -ne $baselineCounts) { throw 'The upgrade changed the baseline counts.' }
Invoke-ComposeStep @labCompose up -d --wait --no-build --pull never api indexer
Test-LifeOSOwner $labCompose $labOwner '/api/proposals'
Test-LifeOSOwner $labCompose $labOwner '/api/schedule/settings'
```

Check the representative records against the private baseline, including saved vectors if present. Replay a recorded approved task proposal in the lab and check its saved `task_id` and unchanged audit count. On the lab only, exercise scheduling and approve a plan. Restart the lab API and verify the same active revision and decision. If using a dynamically assigned port, read the current address with `Invoke-ComposeStep @labCompose port api 8000` after restart. Record the archive SHA-256, source and destination revisions, pinned image ID and check results with the backup.

## 4. Upgrade the verified source

Proceed after the isolated rehearsal passes. Reconfirm the writers are paused. Check the saved archive hash, the source container and both app services' effective database settings. Verify the only Alembic head in the API image built for cutover. The one-off Alembic command pins the captured host and database and applies the target revision before the candidate starts serving requests. Check the revision directly in the recorded source database before and after the migration.

```powershell
Assert-LifeOSBackupHash $archive
if ((Invoke-ComposeStep @candidate ps -q db) -ne $sourceDbContainer) { throw 'Verify the source DB container.' }
Assert-LifeOSSourceTarget
if ((Invoke-LifeOSQuery $sourceDbContainer $sourceDb $counts) -ne $baselineCounts) { throw 'The source counts changed after backup.' }
Invoke-ComposeStep @candidate build api
if ((Invoke-LifeOSQuery $sourceDbContainer $sourceDb $revisionQuery) -ne '0009_proposal_snapshot') {
    throw 'Expected 0009 immediately before applying the upgrade.'
}
Assert-LifeOSSourceTarget
Assert-LifeOSCandidateHead $candidate $sourceDb $sourceHost
Invoke-ComposeStep @candidate run --rm --no-deps --pull never -e "POSTGRES_DB=$sourceDb" -e "POSTGRES_HOST=$sourceHost" `
    api alembic upgrade 0012_plan_proposals
if ((Invoke-LifeOSQuery $sourceDbContainer $sourceDb $revisionQuery) -ne '0012_plan_proposals') {
    throw 'Expected the Phase 3 head in the recorded source database.'
}
if ((Invoke-LifeOSQuery $sourceDbContainer $sourceDb $counts) -ne $baselineCounts) { throw 'The upgrade changed the baseline counts.' }
Assert-LifeOSSourceTarget
Invoke-ComposeStep @candidate up -d --wait --no-build --pull never --no-deps api indexer
Test-LifeOSOwner $candidate $owner '/api/proposals'
Test-LifeOSOwner $candidate $owner '/api/schedule/settings'
```

Read representative records in the upgraded installation. Resume normal writes after those checks pass. Choose the owner zone through the [schedule settings](phase3.md#settings-events-and-availability) when ready to plan.

## 5. Restore and start the pinned Phase 2 image for rollback

Phase 3 migrations require a pre-upgrade backup for recovery. Stop external writers and the candidate. Keep the upgraded database for reconciling changes since backup. Restore into a new empty database, verify its `0009` revision and baseline data, then start the preserved Phase 2 image against that restored database.

In a fresh shell, set the same deployment variables and run section 1. Set `$stamp` to the identifier in the chosen `lifeos-<stamp>.dump`. Run the following in a dedicated shell so its database override cannot affect another operation.

```powershell
if ($stamp -notmatch '^[0-9a-f]{32}$') { throw 'Expected a backup identifier from section 2.' }
$archive = Join-Path $backupDir "lifeos-$stamp.dump"
$imageArchive = Join-Path $backupDir "lifeos-$stamp-image.tar"
$containerDump = "/tmp/lifeos-$stamp.dump"
$baselineCounts = (Get-Content -LiteralPath "$archive.counts" -Raw -ErrorAction Stop).Trim()
Assert-LifeOSBackupHash $archive
Invoke-ComposeStep @candidate stop api indexer
$dbContainer = Invoke-ComposeStep @source ps -q db
if (-not $dbContainer) { throw 'Expected the source DB container.' }
$recoveredDb = "recover_$stamp"
Invoke-ComposeStep @source exec -T db sh -ec 'createdb -U "$POSTGRES_USER" "$1"' sh $recoveredDb
Restore-LifeOSBackup $source $recoveredDb $dbContainer
if ((Invoke-LifeOSQuery $dbContainer $recoveredDb $counts) -ne $baselineCounts) { throw 'Recovery counts differ from backup.' }
if ((Invoke-LifeOSQuery $dbContainer $recoveredDb $revisionQuery) -ne '0009_proposal_snapshot') {
    throw 'Expected the original revision in the recovered database.'
}

$saved = Get-Content -Raw -ErrorAction Stop "$archive.image.json" | ConvertFrom-Json
Invoke-DockerStep image load --input $imageArchive
if ((Invoke-DockerStep image inspect --format '{{.Id}}' $saved.image) -ne $saved.id) {
    throw 'The recovered rollback image ID differs from the original.'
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
if ($selected.services.api.image -ne $saved.image -or $selected.services.indexer.image -ne $saved.image) {
    throw 'Both app services must select the pinned image.'
}
Remove-Variable selected
$recovered = Invoke-ComposeStep @rollback run --rm --no-deps --pull never api alembic current | Out-String
if ($recovered.Trim() -ne '0009_proposal_snapshot (head)') { throw 'Expected the original revision on recovery.' }
Invoke-ComposeStep @rollback up -d --wait --no-deps --no-build --pull never --force-recreate api indexer
$recoveryOwner = Get-Credential -UserName owner -Message 'Recovered LifeOS owner password'
Test-LifeOSOwner $rollback $recoveryOwner '/api/proposals'
Test-LifeOSOwner $rollback $recoveryOwner '/api/categories'
```

Verify representative restored records. Use the saved override for restarts so both app services keep selecting the recovered DB and pinned image. Keep the backup, image, identity, configuration, representative record checks and lab storage private.
