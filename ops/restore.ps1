#Requires -Version 7.3
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ProjectName,
    [Parameter(Mandatory)][string]$EnvFile,
    [Parameter(Mandatory)][string]$Snapshot,
    [string]$OverrideFile
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'backup-common.ps1')
Assert-ProjectName $ProjectName
$Snapshot = Assert-PrivateDirectory $Snapshot
$Manifest = Read-Snapshot $Snapshot
if ($Manifest.project -ceq $ProjectName) { throw 'Restore target must be distinct from the source project.' }

$Target = Get-ComposeTarget $ProjectName $EnvFile $OverrideFile
Assert-FreshTarget $Target
$Image = $Target.model.services.db.image
try {
    Read-DockerObject image $Image | Out-Null
}
catch {
    Invoke-Docker 'Pull the target database image' ($Target.arguments + @('pull', 'db')) | Out-Null
}
# A stopped Docker container reserves the target identity across concurrent invocations, including different working directories.
$Lock = Invoke-Docker 'Reserve restore project' @('create', '--network', 'none', '--name',
    "$ProjectName-lifeos-restore", '--tmpfs', '/var/lib/postgresql/data', '--entrypoint', '/bin/false', $Image)
$Stage = $null
try {
    Assert-FreshTarget $Target $Lock
    $Stage = New-PrivateStage (Split-Path -Parent $Snapshot)
    $Target.restoreId = [guid]::NewGuid().ToString('N')
    # Mark new volumes and the database container so a racing project creation cannot receive the restore.
    $IdentityFile = Join-Path $Stage 'restore-identity.json'
    $Labels = @{ labels = @{ 'org.lifeos.restore' = $Target.restoreId } }
    @{
        services = @{ db = $Labels }
        volumes = @{ postgres_data = $Labels; telegram_state = $Labels }
    } | ConvertTo-Json -Depth 6 | Set-Content -LiteralPath $IdentityFile
    $Target.arguments += @('-f', $IdentityFile)
    Invoke-Docker 'Initialize target database' ($Target.arguments + @('up', '-d', '--no-deps', '--no-recreate', '--wait',
        '--wait-timeout', '90', 'db')) | Out-Null
    $Db = Get-DatabaseContainer $Target
    if ([Math]::Floor((Get-PostgresVersion $Db) / 10000) -ne [Math]::Floor($Manifest.postgresVersion / 10000)) {
        throw 'Target PostgreSQL major version differs from the snapshot.'
    }
    $Existing = Invoke-Database $Db 'Check that target database is empty' psql @('-XAt', '-v', 'ON_ERROR_STOP=1', '-c',
        "SELECT count(*) FROM pg_namespace WHERE nspname NOT IN ('pg_catalog', 'information_schema', 'public') AND nspname NOT LIKE 'pg_%'")
    $PublicObjects = Invoke-Database $Db 'Check target public schema' psql @('-XAt', '-v', 'ON_ERROR_STOP=1', '-c',
        "SELECT count(*) FROM pg_depend WHERE refclassid = 'pg_namespace'::regclass AND refobjid = 'public'::regnamespace")
    if ($Existing -ne '0' -or $PublicObjects -ne '0') { throw 'Target database already contains objects.' }

    $ArchiveInContainer = "/tmp/lifeos-$([guid]::NewGuid().ToString('N')).dump"
    try {
        Invoke-Docker 'Copy database archive for restore' @('cp', (Join-Path $Snapshot 'postgres.dump'),
            "$($Db.Id):$ArchiveInContainer") | Out-Null
        Assert-DockerFileHash $Db $ArchiveInContainer $Manifest.files['postgres.dump']
        if ((Get-ArchiveSchema $Db $ArchiveInContainer) -cne $Manifest.schema) {
            throw 'PostgreSQL archive revision differs from the manifest.'
        }
        if ($Manifest.files.Contains('telegram-state.zip')) {
            $Bundle = Join-Path $Stage 'telegram-state.zip'
            Copy-Item -LiteralPath (Join-Path $Snapshot 'telegram-state.zip') -Destination $Bundle
            if ((Get-FileHash -LiteralPath $Bundle -Algorithm SHA256).Hash -ne $Manifest.files['telegram-state.zip']) {
                throw 'Copied Telegram state checksum mismatch.'
            }
            $BotImage = $Target.model.services.telegram.image
            if ($BotImage -cnotin @(Invoke-Docker 'Check local Telegram image' @('image', 'ls', '--format', '{{.Repository}}:{{.Tag}}', $BotImage))) {
                Invoke-Docker 'Build Telegram state helper image' ($Target.arguments + @('--profile', 'telegram', 'build', 'telegram')) | Out-Null
            }
            Invoke-Docker 'Create stopped target Telegram service' ($Target.arguments + @('--profile', 'telegram',
                'up', '--no-start', '--no-deps', '--no-recreate', '--no-build', 'telegram')) | Out-Null
            $Volume = Get-ProjectVolume $ProjectName 'telegram_state' -RestoreId $Target.restoreId
            Invoke-TelegramState $Target $Volume 'restore' $Bundle
        }
        Invoke-Database $Db 'Restore PostgreSQL transaction' pg_restore @('--exit-on-error', '--single-transaction',
            '--no-owner', '--no-privileges', '--no-password', $ArchiveInContainer) | Out-Null
        $Restored = Invoke-Database $Db 'Verify restored revision' psql @('-XAt', '-v', 'ON_ERROR_STOP=1', '-c',
            'SELECT version_num FROM public.alembic_version')
        if ($Restored -cne $Manifest.schema) { throw 'Restored schema does not match the snapshot.' }
    }
    finally {
        Invoke-Docker 'Remove copied PostgreSQL archive' @('exec', $Db.Id, 'rm', '-f', '--', $ArchiveInContainer) | Out-Null
    }
}
finally {
    try {
        if ($Stage) { Clear-PrivateStage $Stage }
    }
    finally {
        Invoke-Docker 'Release restore project reservation' @('container', 'rm', '-v', $Lock) | Out-Null
    }
}

Write-Output "Restored $ProjectName at schema $($Manifest.schema)."
