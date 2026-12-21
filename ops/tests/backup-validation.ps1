#Requires -Version 7.0
$ErrorActionPreference = 'Stop'
$root = Join-Path ([IO.Path]::GetTempPath()) "lifeos-ops-validation-$([guid]::NewGuid().ToString('N'))"
if ($IsWindows) {
    $Acl = [Security.AccessControl.DirectorySecurity]::new()
    $Acl.SetAccessRuleProtection($true, $false)
    $User = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $Acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($User, 'FullControl',
        'ContainerInherit, ObjectInherit', 'None', 'Allow'))
    [IO.FileSystemAclExtensions]::Create([IO.DirectoryInfo]::new($root), $Acl)
}
else {
    [IO.Directory]::CreateDirectory($root) | Out-Null
    [IO.File]::SetUnixFileMode($root, [IO.UnixFileMode]'UserRead, UserWrite, UserExecute')
}
$restore = Join-Path $PSScriptRoot '../restore.ps1'
try {
    $snapshot = Join-Path $root 'p8-validation-source-20261221T010203Z-0123456789ab'
    [IO.Directory]::CreateDirectory($snapshot) | Out-Null
    $envFile = Join-Path $root 'target.env'
    [IO.File]::WriteAllText($envFile, 'POSTGRES_PASSWORD=synthetic-test-secret')
    $archive = Join-Path $snapshot 'postgres.dump'
    [IO.File]::WriteAllText($archive, 'fixture archive')
    $config = Join-Path $snapshot 'deployment.json'
    [IO.File]::WriteAllText($config, '{}')
    $manifestPath = Join-Path $snapshot 'manifest.json'
    $manifest = @{
        format = 1
        project = 'p8-validation-source'
        snapshot = Split-Path -Leaf $snapshot
        createdUtc = '2026-12-21T01:02:03 UTC'
        schema = '0020_scheduled_plan_proposals'
        postgresVersion = 160011
        databaseId = '1234567890'
        postgresImage = 'sha256:' + ('a' * 64)
        files = @{
            'postgres.dump' = (Get-FileHash -LiteralPath $archive).Hash
            'deployment.json' = (Get-FileHash -LiteralPath $config).Hash
        }
    }

    function Assert-Refused([string]$Project, [string]$Expected) {
        $message = ''
        try {
            & $restore -ProjectName $Project -EnvFile $envFile -Snapshot $snapshot
        }
        catch {
            $message = $_.Exception.Message
        }
        if ($message -notlike "*$Expected*") {
            throw "Expected refusal containing '$Expected', received '$message'."
        }
    }

    $manifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $manifestPath
    Assert-Refused 'p8-validation-source' 'distinct from the source project'

    [IO.File]::AppendAllText($archive, 'changed')
    Assert-Refused 'p8-validation-target' 'Checksum mismatch for postgres.dump'
    [IO.File]::WriteAllText($archive, 'fixture archive')

    $manifest.files['../target.env'] = (Get-FileHash -LiteralPath $envFile).Hash
    $manifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $manifestPath
    Assert-Refused 'p8-validation-target' 'Unexpected manifest file name'

    Write-Output 'Restore refused same project, corrupt archive, and traversal entry.'
}
finally {
    [IO.Directory]::Delete($root, $true)
}
