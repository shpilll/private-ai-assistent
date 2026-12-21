#Requires -Version 7.3

$script:Repository = Split-Path -Parent $PSScriptRoot
$script:SnapshotFiles = @('postgres.dump', 'deployment.json', 'telegram-state.zip')
$script:SchemaPattern = '^[0-9]{4}_[a-z0-9_]{1,27}$'

function Assert-ProjectName([string]$Name) {
    if ($Name -cnotmatch '^[a-z0-9][a-z0-9_-]{0,62}$') {
        throw 'Use an explicitly named Compose project (lowercase letters, digits, hyphens and underscores).'
    }
}

function Get-SafeItem([string]$Path, [switch]$Directory) {
    $Item = Get-Item -LiteralPath $Path -Force
    if ($Item.PSProvider.Name -ne 'FileSystem' -or $Item.PSIsContainer -ne $Directory.IsPresent) {
        throw "Unexpected filesystem item type at $Path."
    }
    for ($Part = $Item; $null -ne $Part; $Part = $Part.Parent) {
        if ($Part.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "Symbolic links and junctions are forbidden at $Path."
        }
        if ($Part -is [IO.FileInfo]) { $Part = $Part.Directory }
        if ($null -ne $Part -and ($Part.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Symbolic links and junctions are forbidden at $Path."
        }
    }
    return $Item
}

function Assert-PrivateAcl($Item) {
    if ($IsWindows) {
        $Acl = Get-Acl -LiteralPath $Item.FullName
        $Owner = $Acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
        $Me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        $Trusted = @($Me, 'S-1-5-18', 'S-1-5-32-544')
        if ($Owner -notin $Trusted) { throw 'Backup path must be owned by the current user or a system administrator.' }
        $Rules = $Acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])
        foreach ($Rule in $Rules) {
            if ($Rule.AccessControlType -eq 'Allow' -and $Rule.IdentityReference.Value -notin ($Trusted + 'S-1-3-0')) {
                throw 'Backup path grants access to other accounts. Choose a private directory.'
            }
        }
    }
    else {
        $OtherPermissions = [IO.UnixFileMode]'GroupRead, GroupWrite, GroupExecute, OtherRead, OtherWrite, OtherExecute'
        if ([IO.File]::GetUnixFileMode($Item.FullName) -band $OtherPermissions) {
            throw 'Backup paths must grant access only to their owner.'
        }
    }
}

function Assert-PrivateDirectory([string]$Path) {
    $Item = Get-SafeItem $Path -Directory
    $Relative = [IO.Path]::GetRelativePath($script:Repository, $Item.FullName)
    if (-not [IO.Path]::IsPathRooted($Relative) -and $Relative -ne '..' -and
        -not $Relative.StartsWith('..' + [IO.Path]::DirectorySeparatorChar)) {
        throw 'Use a private backup directory outside the repository.'
    }
    Assert-PrivateAcl $Item
    return $Item.FullName
}

function Protect-SnapshotFile($Item) {
    if (-not $IsWindows) {
        [IO.File]::SetUnixFileMode($Item.FullName, [IO.UnixFileMode]'UserRead, UserWrite')
    }
    Assert-PrivateAcl $Item
}

function New-PrivateStage([string]$Parent) {
    $Path = Join-Path $Parent ".lifeos-stage-$([guid]::NewGuid().ToString('N'))"
    if ($IsWindows) {
        $Acl = [Security.AccessControl.DirectorySecurity]::new()
        $Acl.SetAccessRuleProtection($true, $false)
        $User = [Security.Principal.WindowsIdentity]::GetCurrent().User
        $Acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($User, 'FullControl',
            'ContainerInherit, ObjectInherit', 'None', 'Allow'))
        [IO.FileSystemAclExtensions]::Create([IO.DirectoryInfo]::new($Path), $Acl)
    }
    else {
        [IO.Directory]::CreateDirectory($Path, [IO.UnixFileMode]'UserRead, UserWrite, UserExecute') | Out-Null
    }
    return Assert-PrivateDirectory $Path
}

function Invoke-Docker([string]$Operation, [string[]]$Arguments) {
    $PSNativeCommandUseErrorActionPreference = $false
    $Lines = & docker @Arguments 2>$null
    if ($LASTEXITCODE -ne 0) { throw "$Operation failed (Docker exit $LASTEXITCODE)." }
    return $Lines
}

function Read-DockerObject([string]$Kind, [string]$Name) {
    $Json = Invoke-Docker "Inspect $Kind" @($Kind, 'inspect', '--format', '{{json .}}', $Name)
    return $Json | ConvertFrom-Json -AsHashtable
}

function Copy-ComposeInput([string]$Source, [string]$Destination) {
    $SourceFile = Get-SafeItem $Source
    $Reader = [IO.File]::Open($SourceFile.FullName, 'Open', 'Read', 'Read')
    try {
        if ($Reader.Length -gt 1048576) { throw 'Compose input exceeds its size limit.' }
        $Writer = [IO.File]::Open($Destination, 'CreateNew', 'Write', 'None')
        try {
            $Reader.CopyTo($Writer)
        }
        finally {
            $Writer.Dispose()
        }
    }
    finally {
        $Reader.Dispose()
    }
    return [IO.File]::Open($Destination, 'Open', 'Read', 'Read')
}

function Close-ComposeInputs($Target) {
    foreach ($Handle in $Target.handles) { $Handle.Dispose() }
}

function Get-ComposeTarget([string]$Project, [string]$EnvPath, [string]$OverridePath, [string]$Stage) {
    Assert-ProjectName $Project
    $Handles = [System.Collections.Generic.List[IO.FileStream]]::new()
    $Subnet = $null
    try {
        $EnvFile = Join-Path $Stage 'deployment.env'
        $Handles.Add((Copy-ComposeInput $EnvPath $EnvFile))
        $EnvPath = $EnvFile
        $Base = @('compose', '--project-name', $Project, '--project-directory', $script:Repository,
            '--env-file', $EnvPath, '-f', (Join-Path $script:Repository 'compose.yaml'))
        $Arguments = $Base
        if ($OverridePath) {
            $Request = Join-Path $Stage 'requested-override.yaml'
            $Handles.Add((Copy-ComposeInput $OverridePath $Request))
            $Arguments += @('-f', $Request)
        }
        $Model = (Invoke-Docker 'Resolve Compose project' ($Arguments + @('--profile', '*', 'config', '--format', 'json'))) |
            ConvertFrom-Json -AsHashtable
        if ($OverridePath) {
            $Reference = (Invoke-Docker 'Resolve base Compose project' ($Base + @('--profile', '*', 'config', '--format', 'json'))) |
                ConvertFrom-Json -AsHashtable
            if ($Model.networks.default.ipam.Count -gt 0) {
                $Ipam = $Model.networks.default.ipam
                if ($Ipam.Count -ne 1 -or $Ipam.config.Count -ne 1 -or $Ipam.config[0].Count -ne 1 -or
                    $Ipam.config[0].subnet -cnotmatch '^[0-9.]+/[0-9]{1,2}$') {
                    throw 'Override must specify only an IPv4 subnet on the default network.'
                }
                $Subnet = $Ipam.config[0].subnet
                $Model.networks.default.Remove('ipam')
                $Reference.networks.default.Remove('ipam')
            }
            if (($Model | ConvertTo-Json -Depth 50 -Compress) -cne ($Reference | ConvertTo-Json -Depth 50 -Compress)) {
                throw 'Override may only select the default network subnet.'
            }
        }
        # Never pass the caller's YAML to a mutating command, even indirectly through an include.
        $Arguments = $Base
        if ($Subnet) {
            $NetworkFile = Join-Path $Stage 'network-only.json'
            @{ networks = @{ default = @{ ipam = @{ config = @(@{ subnet = $Subnet }) } } } } |
                ConvertTo-Json -Depth 8 | Set-Content -LiteralPath $NetworkFile
            $Handles.Add([IO.File]::Open($NetworkFile, 'Open', 'Read', 'Read'))
            $Arguments += @('-f', $NetworkFile)
        }
        if ($Model.name -cne $Project -or $Model.networks.default.name -cne "${Project}_default") {
            throw 'Unexpected Compose project or network identity.'
        }
        foreach ($Volume in @('postgres_data', 'telegram_state', 'telegram_models')) {
            $Spec = $Model.volumes[$Volume]
            if ($Spec.name -cne "${Project}_$Volume" -or $Spec.external -or $Spec.driver_opts -or
                ($Spec.driver -and $Spec.driver -cne 'local')) {
                throw 'Unexpected Compose volume definition.'
            }
        }
        return @{ arguments = $Arguments; model = $Model; project = $Project; handles = $Handles }
    }
    catch {
        foreach ($Handle in $Handles) { $Handle.Dispose() }
        throw
    }
}

function Get-ProjectVolume([string]$Project, [string]$Volume, [switch]$Optional, [string]$RestoreId) {
    $Name = "${Project}_$Volume"
    if ($Optional -and $Name -cnotin @(Invoke-Docker 'List Docker volumes' @('volume', 'ls', '-q'))) { return }
    $Info = Read-DockerObject volume $Name
    if ($Info.Name -cne $Name -or $Info.Driver -cne 'local' -or $Info.Options.Count -or
        $Info.Labels['com.docker.compose.project'] -cne $Project -or
        $Info.Labels['com.docker.compose.volume'] -cne $Volume -or
        ($RestoreId -and $Info.Labels['org.lifeos.restore'] -cne $RestoreId)) {
        throw "Docker volume identity mismatch for $Name."
    }
    return $Info.Name
}

function New-RestoreVolume($Target, [string]$Volume) {
    $Project = $Target.project
    # Verify a nonce after Docker's idempotent create so an existing volume cannot be adopted.
    # Compose's identity labels allow regular startup to reuse the volume without a temporary config hash.
    Invoke-Docker 'Allocate fresh restore volume' @('volume', 'create', '--driver', 'local',
        '--label', "com.docker.compose.project=$Project", '--label', "com.docker.compose.volume=$Volume",
        '--label', "org.lifeos.restore=$($Target.restoreId)", "${Project}_$Volume") | Out-Null
    return Get-ProjectVolume $Project $Volume -RestoreId $Target.restoreId
}

function Get-DatabaseContainer($Target) {
    $Ids = @(Invoke-Docker 'Locate project database' ($Target.arguments + @('ps', '-q', 'db')))
    if ($Ids.Count -ne 1) { throw 'The named project must have exactly one running database container.' }
    $Db = Read-DockerObject container $Ids[0]
    $Mounts = @($Db.Mounts | Where-Object Destination -ceq '/var/lib/postgresql/data')
    $Volume = Get-ProjectVolume $Target.project 'postgres_data' -RestoreId $Target.restoreId
    if ($Db.Config.Labels['com.docker.compose.project'] -cne $Target.project -or
        $Db.Config.Labels['com.docker.compose.service'] -cne 'db' -or
        $Db.Config.Labels['com.docker.compose.oneoff'] -cne 'False' -or
        -not $Db.State.Running -or $Mounts.Count -ne 1 -or
        $Mounts[0].Type -cne 'volume' -or $Mounts[0].Name -cne $Volume) {
        throw 'Running database container identity mismatch.'
    }
    return $Db
}

function Invoke-Database($Db, [string]$Operation, [string]$Command, [string[]]$Arguments) {
    # Use the running container's own identity and local socket. Keep values out of the host command line.
    Invoke-Docker $Operation (@('exec', $Db.Id, 'sh', '-ec',
        'exec "$0" -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"', $Command) + $Arguments)
}

function Get-PostgresVersion($Db) {
    $Version = Invoke-Database $Db 'Read PostgreSQL version' psql @('-XAt', '-v', 'ON_ERROR_STOP=1', '-c', 'SHOW server_version_num')
    return [int]$Version
}

function Get-ArchiveSchema($Db, [string]$Archive) {
    $Lines = @(Invoke-Docker 'Read archive migration revision' @('exec', $Db.Id, 'pg_restore',
        '--data-only', '--schema=public', '--table=alembic_version', '--file=-', $Archive))
    $Copy = [array]::IndexOf($Lines, 'COPY public.alembic_version (version_num) FROM stdin;')
    if ($Copy -lt 0 -or $Lines[$Copy + 1] -cnotmatch $script:SchemaPattern -or $Lines[$Copy + 2] -cne '\.') {
        throw 'The PostgreSQL archive must contain one LifeOS migration revision.'
    }
    return $Lines[$Copy + 1]
}

function Write-DeploymentConfig($Model, [string]$Destination) {
    $Settings = [ordered]@{}
    $Ports = @($Model.services.api.ports)
    if ($Ports.Count -eq 1 -and $Ports[0].published -cmatch '^\d{1,5}$') {
        $Settings['API_PORT'] = [int]$Ports[0].published
    }
    foreach ($Name in @('LIFEOS_AGENT_CHAT_CALLS', 'LIFEOS_AGENT_TOOL_CALLS', 'LIFEOS_AGENT_TIMEOUT_SECONDS',
        'LIFEOS_AGENT_CONTEXT_BYTES', 'LIFEOS_AGENT_TOOL_RECORDS', 'LIFEOS_AGENT_RAG_BYTES',
        'LIFEOS_AGENT_MESSAGE_CHARS', 'LIFEOS_AGENT_RETRIES', 'LIFEOS_AGENT_CONTEXT_MESSAGES',
        'LIFEOS_AGENT_CONTEXT_TTL_SECONDS', 'LIFEOS_AGENT_CONTEXT_SESSIONS')) {
        $Value = $Model.services.api.environment[$Name]
        if ($Value -cmatch '^\d{1,9}$') { $Settings[$Name] = [int]$Value }
    }
    $Stt = $Model.services.telegram.environment.TELEGRAM_STT_PROVIDER
    if ($Stt -cin @('off', 'whisper')) { $Settings['TELEGRAM_STT_PROVIDER'] = $Stt }
    $Voice = $Model.services.telegram.build.args.LIFEOS_TELEGRAM_WITH_WHISPER
    if ($Voice -cin @('0', '1')) { $Settings['LIFEOS_TELEGRAM_WITH_WHISPER'] = [int]$Voice }
    $Settings | ConvertTo-Json | Set-Content -LiteralPath $Destination
}

function Read-Snapshot([string]$Path) {
    $Path = Assert-PrivateDirectory $Path
    $ManifestFile = Get-SafeItem (Join-Path $Path 'manifest.json')
    Assert-PrivateAcl $ManifestFile
    $ManifestPath = $ManifestFile.FullName
    if ((Get-Item -LiteralPath $ManifestPath).Length -gt 16384) { throw 'Manifest exceeds its size limit.' }
    $Manifest = Get-Content -LiteralPath $ManifestPath -Raw | ConvertFrom-Json -AsHashtable
    if ($Manifest.format -isnot [long] -or $Manifest.format -ne 1 -or
        $Manifest.project -isnot [string] -or $Manifest.schema -cnotmatch $script:SchemaPattern -or
        $Manifest.postgresVersion -isnot [long] -or $Manifest.postgresVersion -lt 160000 -or
        $Manifest.postgresImage -cnotmatch '^sha256:[0-9a-f]{64}$' -or
        $Manifest.databaseId -cnotmatch '^[0-9]{1,20}$' -or
        $Manifest.createdUtc -cnotmatch '^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d UTC$' -or
        $Manifest.files -isnot [System.Collections.IDictionary]) {
        throw 'Invalid LifeOS backup manifest.'
    }
    Assert-ProjectName $Manifest.project
    $Stamp = [DateTimeOffset]::ParseExact($Manifest.createdUtc, "yyyy-MM-dd'T'HH:mm:ss' UTC'", [cultureinfo]::InvariantCulture)
    $Prefix = [regex]::Escape($Manifest.project + '-' + $Stamp.ToString("yyyyMMdd'T'HHmmss'Z'"))
    if ($Manifest.snapshot -cne (Split-Path -Leaf $Path) -or $Manifest.snapshot -cnotmatch "^$Prefix-[0-9a-f]{12}$") {
        throw 'Snapshot directory identity does not match the manifest.'
    }
    foreach ($Name in $Manifest.files.Keys) {
        if ($Name -cnotin $script:SnapshotFiles) { throw 'Unexpected manifest file name.' }
    }
    if (-not $Manifest.files.Contains('postgres.dump') -or -not $Manifest.files.Contains('deployment.json')) {
        throw 'Manifest is missing required artifacts.'
    }
    $Entries = @(Get-ChildItem -LiteralPath $Path -Force | ForEach-Object Name)
    if ($Entries.Count -ne $Manifest.files.Count + 1 -or @(Compare-Object $Entries (@('manifest.json') + @($Manifest.files.Keys)) -CaseSensitive).Count) {
        throw 'Snapshot contains unexpected entries.'
    }
    foreach ($Name in $Manifest.files.Keys) {
        $File = Get-SafeItem (Join-Path $Path $Name)
        Assert-PrivateAcl $File
        if ($Manifest.files[$Name] -cnotmatch '^[0-9A-Fa-f]{64}$' -or
            (Get-FileHash -LiteralPath $File.FullName -Algorithm SHA256).Hash -ne $Manifest.files[$Name]) {
            throw "Checksum mismatch for $Name."
        }
    }
    return $Manifest
}

function Invoke-TelegramState($Target, [string]$Volume, [string]$Mode, [string]$Archive) {
    $Image = $Target.model.services.telegram.image
    $ImageId = (Read-DockerObject image $Image).Id
    $Helper = Invoke-Docker 'Create Telegram state helper' @('create', '--network', 'none',
        '--user', '10001:10001', '--mount', "type=volume,source=$Volume,target=/state",
        '--entrypoint', 'python', $ImageId, '/tmp/telegram-state.py', $Mode)
    try {
        Invoke-Docker 'Copy Telegram state helper' @('cp', (Join-Path $PSScriptRoot 'telegram-state.py'),
            "${Helper}:/tmp/telegram-state.py") | Out-Null
        if ($Mode -eq 'restore') {
            # docker cp preserves restrictive host permissions. Grant the helper read access only inside its container.
            $Readable = Join-Path (Split-Path -Parent $Archive) 'telegram-helper-input.zip'
            try {
                Copy-Item -LiteralPath $Archive -Destination $Readable
                if (-not $IsWindows) {
                    [IO.File]::SetUnixFileMode($Readable, [IO.UnixFileMode]'UserRead, UserWrite, GroupRead, OtherRead')
                }
                Invoke-Docker 'Copy Telegram state for restore' @('cp', $Readable, "${Helper}:/tmp/telegram-state.zip") | Out-Null
            }
            finally {
                if ([IO.File]::Exists($Readable)) { [IO.File]::Delete($Readable) }
            }
        }
        Invoke-Docker "Run Telegram state $Mode" @('start', '-a', $Helper) | Out-Null
        if ((Read-DockerObject container $Helper).State.ExitCode -ne 0) { throw "Telegram state $Mode failed." }
        if ($Mode -eq 'backup') {
            # Copy failure is distinguished from absent state by the helper's explicit marker.
            $Logs = @(Invoke-Docker 'Read Telegram state result' @('logs', $Helper))
            if ($Logs -ccontains 'archive-ready') {
                Invoke-Docker 'Copy Telegram state backup' @('cp', "${Helper}:/tmp/telegram-state.zip", $Archive) | Out-Null
            }
        }
    }
    finally {
        Invoke-Docker 'Remove Telegram state helper' @('container', 'rm', '-f', $Helper) | Out-Null
    }
}



function Clear-PrivateStage([string]$Path) {
    $Folder = Get-SafeItem $Path -Directory
    if ($Folder.Name -cnotmatch '^\.lifeos-stage-[0-9a-f]{32}$') { throw 'Unexpected staging directory identity.' }
    Remove-Item -LiteralPath $Folder.FullName -Recurse -Force
}

function Assert-FreshTarget($Target, [string]$Lock = '') {
    $Project = $Target.project
    $Filter = "label=com.docker.compose.project=$Project"
    $Containers = @(Invoke-Docker 'Check target Docker containers' @('ps', '-aq', '--filter', $Filter))
    $Networks = @(Invoke-Docker 'Check target Docker networks' @('network', 'ls', '-q', '--filter', $Filter))
    $Volumes = @(Invoke-Docker 'Check target Docker volumes' @('volume', 'ls', '-q', '--filter', $Filter))
    $Names = @(Invoke-Docker 'Check Docker container names' @('ps', '-a', '--format', '{{.Names}}'))
    $NetworkNames = @(Invoke-Docker 'Check Docker network names' @('network', 'ls', '--format', '{{.Name}}'))
    $VolumeNames = @(Invoke-Docker 'Check Docker volume names' @('volume', 'ls', '-q'))
    if ($Containers.Count -or $Networks.Count -or $Volumes.Count -or
        ($Names -cmatch ("^" + [regex]::Escape($Project) + "-(db|api|indexer|automation|telegram)-[0-9]+$")) -or
        "${Project}_default" -cin $NetworkNames -or "${Project}_postgres_data" -cin $VolumeNames -or
        "${Project}_telegram_state" -cin $VolumeNames -or "${Project}_telegram_models" -cin $VolumeNames -or
        (-not $Lock -and "${Project}-lifeos-restore" -cin $Names)) {
        throw 'Restore target is not fresh. Existing Docker resources were found for the named project.'
    }
}

function Assert-DockerFileHash($Db, [string]$Path, [string]$Expected) {
    $Line = Invoke-Docker 'Check copied database archive' @('exec', $Db.Id, 'sha256sum', $Path)
    if (($Line -split '\s+', 2)[0] -ne $Expected) { throw 'Copied database archive checksum mismatch.' }
}
