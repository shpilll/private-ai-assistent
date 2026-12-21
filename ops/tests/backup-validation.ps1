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

    function Assert-Refused([string]$Project, [string]$Expected, [string]$OverridePath) {
        $message = ''
        try {
            & $restore -ProjectName $Project -EnvFile $envFile -Snapshot $snapshot -OverrideFile $OverridePath
        }
        catch {
            $message = $_.Exception.Message
        }
        if ($message -notlike "*$Expected*") {
            throw "Expected refusal containing '$Expected', received '$message'."
        }
    }

    $manifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $manifestPath
    if (-not $IsWindows) {
        foreach ($PrivateFile in @($archive, $config, $manifestPath)) {
            [IO.File]::SetUnixFileMode($PrivateFile, [IO.UnixFileMode]'UserRead, UserWrite')
        }
    }
    Assert-Refused 'p8-validation-source' 'distinct from the source project'

    [IO.File]::AppendAllText($archive, 'changed')
    Assert-Refused 'p8-validation-target' 'Checksum mismatch for postgres.dump'
    [IO.File]::WriteAllText($archive, 'fixture archive')

    $manifest.files['../target.env'] = (Get-FileHash -LiteralPath $envFile).Hash
    $manifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $manifestPath
    Assert-Refused 'p8-validation-target' 'Unexpected manifest file name'

    . (Join-Path $PSScriptRoot '../backup-common.ps1')
    $Stage = New-PrivateStage $root
    $Target = $null
    try {
        $Override = Join-Path $root 'network.yaml'
        $Subnet = '10.244.103.0/24'
        $OtherSubnet = '10.244.104.0/24'
        [IO.File]::WriteAllText($envFile, "API_PORT=18843`nLIFEOS_OWNER_TOKEN=synthetic-stage-only-token")
        $OverrideText = "networks:`n  default:`n    ipam:`n      config:`n        - subnet: "
        [IO.File]::WriteAllText($Override, $OverrideText + $Subnet)
        $Target = Get-ComposeTarget 'p8-validation-target' $envFile $Override $Stage
        $CopiedEnv = $Target.arguments[[array]::IndexOf($Target.arguments, '--env-file') + 1]
        Assert-PrivateAcl (Get-SafeItem $CopiedEnv)
        if ($IsWindows) {
            $WriteBlocked = $false
            try {
                $ExtraHandle = [IO.File]::Open($CopiedEnv, 'Open', 'Write', 'None')
                $ExtraHandle.Dispose()
            }
            catch [IO.IOException] {
                $WriteBlocked = $true
            }
            if (-not $WriteBlocked) { throw 'Compose staged env file was writable during execution.' }
        }
        [IO.File]::WriteAllText($envFile, 'API_PORT=18844')
        [IO.File]::WriteAllText($Override, $OverrideText + $OtherSubnet)

        $Model = (Invoke-Docker 'Resolve frozen Compose arguments' ($Target.arguments + @('config', '--format', 'json'))) |
            ConvertFrom-Json -AsHashtable
        if ($Model.services.api.ports[0].published -ne '18843' -or
            $Model.networks.default.ipam.config[0].subnet -cne $Subnet) {
            throw 'Compose reread the mutable source input after verification.'
        }
    }
    finally {
        Close-ComposeInputs $Target
        Clear-PrivateStage $Stage
    }
    if (Test-Path -LiteralPath $Stage) { throw 'Private Compose staging files were not cleaned up.' }

    $manifest.files.Remove('../target.env')
    $manifest | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $manifestPath
    [IO.File]::WriteAllText($envFile, 'LIFEOS_OWNER_TOKEN=synthetic-stage-only-token')
    [IO.File]::WriteAllText($Override, 'broken: [')
    Assert-Refused 'p8-validation-target' 'Resolve Compose project failed' $Override
    if (Get-ChildItem -LiteralPath $root -Directory -Force -Filter '.lifeos-stage-*') {
        throw 'Restore left staged deployment credentials after a configuration error.'
    }

    Write-Output 'Restore refused same project, corrupt archive, and traversal entry. Compose retained validated inputs after caller edits and cleaned private staging.'
}
finally {
    [IO.Directory]::Delete($root, $true)
}
