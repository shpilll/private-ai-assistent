#Requires -Version 7.3
[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ProjectName,
    [Parameter(Mandatory)][string]$EnvFile,
    [Parameter(Mandatory)][string]$BackupRoot,
    [ValidateRange(1, 2147483647)][int]$Keep,
    [string]$OverrideFile
)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'backup-common.ps1')
Assert-ProjectName $ProjectName
$BackupRoot = Assert-PrivateDirectory $BackupRoot
# Serialize publication and retention in this private directory.
$LockPath = Join-Path $BackupRoot ".lifeos-backup-$ProjectName.lock"
if (Test-Path -LiteralPath $LockPath) { Get-SafeItem $LockPath | Out-Null }
try {
    $Lock = [IO.File]::Open($LockPath, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::Write, [IO.FileShare]::None)
}
catch [IO.IOException] {
    throw 'The backup directory is already in use for this project or its lock cannot be opened.'
}
$InputStage = $null
$Target = $null
try {
    $InputStage = New-PrivateStage $BackupRoot
    $Target = Get-ComposeTarget $ProjectName $EnvFile $OverrideFile $InputStage
    $Db = Get-DatabaseContainer $Target
    $DatabaseId = Invoke-Database $Db 'Read database identity' psql @('-XAt', '-v', 'ON_ERROR_STOP=1', '-c',
        'SELECT system_identifier FROM pg_control_system()')
    if ($DatabaseId -cnotmatch '^[0-9]{1,20}$') { throw 'Invalid PostgreSQL system identity.' }
    $Version = Get-PostgresVersion $Db
    $Now = [DateTime]::UtcNow
    $Id = [guid]::NewGuid().ToString('N')
    $Name = "$ProjectName-$($Now.ToString("yyyyMMdd'T'HHmmss'Z'"))-$($Id.Substring(0, 12))"
    $ArchiveInContainer = "/tmp/lifeos-$Id.dump"
    $Stage = New-PrivateStage $BackupRoot
    try {
        $SnapshotPath = Join-Path $Stage $Name
        if ($IsWindows) {
            $Snapshot = [IO.Directory]::CreateDirectory($SnapshotPath)
        }
        else {
            $Snapshot = [IO.Directory]::CreateDirectory($SnapshotPath, [IO.UnixFileMode]'UserRead, UserWrite, UserExecute')
        }
        $Archive = Join-Path $Snapshot.FullName 'postgres.dump'
        try {
            Invoke-Database $Db 'Back up PostgreSQL' pg_dump @('--format=custom', '--no-password', "--file=$ArchiveInContainer") | Out-Null
            $Schema = Get-ArchiveSchema $Db $ArchiveInContainer
            Invoke-Docker 'Copy PostgreSQL archive' @('cp', "$($Db.Id):$ArchiveInContainer", $Archive) | Out-Null
            Assert-DockerFileHash $Db $ArchiveInContainer (Get-FileHash -LiteralPath $Archive -Algorithm SHA256).Hash
        }
        finally {
            Invoke-Docker 'Remove temporary PostgreSQL archive' @('exec', $Db.Id, 'rm', '-f', '--', $ArchiveInContainer) | Out-Null
        }

        $State = Get-ProjectVolume $ProjectName 'telegram_state' -Optional
        if ($State) {
            Invoke-TelegramState $Target $State 'backup' (Join-Path $Snapshot.FullName 'telegram-state.zip')
        }
        Write-DeploymentConfig $Target.model (Join-Path $Snapshot.FullName 'deployment.json')
        $Files = [ordered]@{}
        foreach ($File in Get-ChildItem -LiteralPath $Snapshot.FullName -File) {
            Protect-SnapshotFile $File
            $Files[$File.Name] = (Get-FileHash -LiteralPath $File.FullName -Algorithm SHA256).Hash
        }
        @{
            format = 1
            project = $ProjectName
            snapshot = $Name
            createdUtc = $Now.ToString("yyyy-MM-dd'T'HH:mm:ss' UTC'", [cultureinfo]::InvariantCulture)
            schema = $Schema
            databaseId = [string]$DatabaseId
            postgresVersion = $Version
            postgresImage = $Db.Image
            files = $Files
        } | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath (Join-Path $Snapshot.FullName 'manifest.json')
        Protect-SnapshotFile (Get-Item -LiteralPath (Join-Path $Snapshot.FullName 'manifest.json'))
        Read-Snapshot $Snapshot.FullName | Out-Null
        $Published = Join-Path $BackupRoot $Name
        [IO.Directory]::Move($Snapshot.FullName, $Published)
    }
    finally {
        Clear-PrivateStage $Stage
    }

    Write-Output $Published
    if ($PSBoundParameters.ContainsKey('Keep')) {
        $Candidates = foreach ($Candidate in Get-ChildItem -LiteralPath $BackupRoot -Directory -Force) {
            if (-not $Candidate.Name.StartsWith("$ProjectName-", [StringComparison]::Ordinal)) { continue }
            try {
                $Manifest = Read-Snapshot $Candidate.FullName
            }
            catch {
                Write-Warning "Retention skipped an unverified directory: $($Candidate.Name)"
                continue
            }
            if ($Manifest.project -ceq $ProjectName -and $Manifest.databaseId -ceq $DatabaseId -and
                $Candidate.FullName -cne $Published) { $Manifest }
        }
        foreach ($Manifest in $Candidates | Sort-Object createdUtc, snapshot -Descending | Select-Object -Skip ($Keep - 1)) {
            $OldPath = Join-Path $BackupRoot $Manifest.snapshot
            # Recheck the intended directory and file contents before deleting only its fixed files.
            $Current = Read-Snapshot $OldPath
            if ($Current.project -cne $ProjectName -or $Current.databaseId -cne $DatabaseId) { continue }
            foreach ($File in $Current.files.Keys) { [IO.File]::Delete((Join-Path $OldPath $File)) }
            [IO.File]::Delete((Join-Path $OldPath 'manifest.json'))
            [IO.Directory]::Delete($OldPath)
        }
    }
}
finally {
    try {
        Close-ComposeInputs $Target
        if ($InputStage) { Clear-PrivateStage $InputStage }
    }
    finally {
        $Lock.Dispose()
    }
}
