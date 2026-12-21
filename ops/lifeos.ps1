#Requires -Version 7.0
param(
    [Parameter(Mandatory)][ValidateSet('Validate','Start','Stop','Status','Resources','Logs')][string]$Action,
    [Parameter(Mandatory)][ValidatePattern('^[a-z0-9][a-z0-9_-]*$')][string]$ProjectName,
    [Parameter(Mandatory)][string]$EnvFile,
    [string[]]$OverrideFile = @(),
    [switch]$Automation,
    [switch]$Telegram,
    [switch]$NoBuild
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$resolvedEnv = (Get-Item -LiteralPath $EnvFile).FullName
if (!(Test-Path -LiteralPath $resolvedEnv -PathType Leaf)) { throw 'Supply an existing deployment env file.' }
$compose = @('--project-directory', $repo, '--env-file', $resolvedEnv, '-p', $ProjectName,
    '-f', (Join-Path $repo 'compose.yaml'))
foreach ($file in $OverrideFile) {
    if (!(Test-Path -LiteralPath $file -PathType Leaf)) { throw 'A Compose override is missing.' }
    $compose += @('-f', (Resolve-Path -LiteralPath $file).Path)
}

function Invoke-Compose {
    docker compose @compose @args
    if ($LASTEXITCODE -ne 0) { throw 'Docker Compose failed. Check Docker Desktop and the selected project.' }
}

function Assert-ProjectVolume($config, $service, [string]$name, [string]$target) {
    $volume = $config.volumes.$name
    $mounts = @($service.volumes | Where-Object { $_.target -ceq $target })
    if ($volume.name -cne "${ProjectName}_$name" -or $volume.external -or $volume.driver_opts -or
        ($volume.driver -and $volume.driver -cne 'local') -or $mounts.Count -ne 1 -or
        $mounts[0].type -cne 'volume' -or $mounts[0].source -cne $name -or $mounts[0].read_only) {
        throw "Use the project-owned $name volume."
    }
}

function Assert-LocalConfig {
    # Inspect effective settings, including shell and override precedence, without displaying the JSON.
    $raw = docker compose @compose config --format json 2>$null
    if ($LASTEXITCODE -ne 0) { throw 'Invalid Compose configuration. Check the env file and optional overrides.' }
    $config = $raw | Out-String | ConvertFrom-Json
    if ($config.name -cne $ProjectName) { throw 'Unexpected Compose project.' }
    $services = $config.services
    if ([bool]$services.automation -ne $Automation.IsPresent -or [bool]$services.telegram -ne $Telegram.IsPresent) {
        throw 'Use the explicit launcher switches to activate Automation and Telegram.'
    }
    if ($config.networks.default.name -cne "${ProjectName}_default" -or $config.networks.default.external) {
        throw 'Use the selected project-owned default network.'
    }
    Assert-ProjectVolume $config $services.db 'postgres_data' '/var/lib/postgresql/data'
    $port = @($services.api.ports)
    if ($port.Count -ne 1 -or $port[0].host_ip -cne '127.0.0.1' -or
        $port[0].target -ne 8000 -or $port[0].protocol -cne 'tcp') { throw 'Publish API port 8000 over IPv4 loopback only.' }
    foreach ($entry in $services.PSObject.Properties) {
        $service = $entry.Value
        $networks = @($service.networks.PSObject.Properties.Name)
        if ($service.network_mode -or $service.extra_hosts -or $service.links -or $service.networks.default.aliases -or
            $networks.Count -ne 1 -or $networks[0] -cne 'default' -or
            ($entry.Name -ne 'api' -and $service.ports)) {
            throw 'Use the Compose network and give only the loopback API a published port.'
        }
        if ($service.logging.driver -ne 'json-file' -or $service.logging.options.'max-size' -notmatch '^[1-9][0-9]*[kmg]$' -or
            $service.logging.options.'max-file' -notmatch '^[1-9][0-9]*$') { throw 'Configure finite Docker log rotation.' }
    }
    $api = $services.api.environment
    $db = $services.db.environment
    if ($api.LIFEOS_OWNER_TOKEN -cnotmatch '^[\x21-\x7e]{32,4096}$') { throw 'Set an owner token with at least 32 printable, non-space characters.' }
    if ($db.POSTGRES_PASSWORD.Length -lt 16 -or $db.POSTGRES_PASSWORD -eq 'local-development') { throw 'Set a deployment PostgreSQL password of at least 16 characters.' }
    if (!$db.POSTGRES_USER -or !$db.POSTGRES_DB -or $db.POSTGRES_HOST_AUTH_METHOD -eq 'trust') {
        throw 'Set authenticated PostgreSQL database and user configuration.'
    }
    foreach ($name in @('api','indexer','automation')) {
        if (!$services.$name) { continue }
        $dbClient = $services.$name.environment
        if ($dbClient.POSTGRES_HOST -cne 'db' -or ($dbClient.POSTGRES_PORT -and $dbClient.POSTGRES_PORT -cne '5432') -or
            $dbClient.POSTGRES_DB -cne $db.POSTGRES_DB -or
            $dbClient.POSTGRES_USER -cne $db.POSTGRES_USER -or $dbClient.POSTGRES_PASSWORD -cne $db.POSTGRES_PASSWORD) {
            throw 'Application services must target the selected PostgreSQL service with matching credentials.'
        }
    }
    foreach ($name in @('api','indexer')) {
        $settings = $services.$name.environment
        if ($settings.OPENROUTER_API_KEY -and
            (($settings.OPENROUTER_CHAT_MODEL -cne 'openrouter/free' -and $settings.OPENROUTER_CHAT_MODEL -cnotmatch '^[\w.-]+/[\w.-]+:free$') -or
             $settings.OPENROUTER_EMBEDDING_MODEL -cnotmatch '^[\w.-]+/[\w.-]+:free$')) {
            throw 'Select openrouter/free or a :free chat model and a :free embedding model.'
        }
    }
    if ($Telegram) {
        Assert-ProjectVolume $config $services.telegram 'telegram_state' '/state'
        $bot = $services.telegram.environment
        if ($bot.TELEGRAM_BOT_TOKEN -cnotmatch '^[0-9]{6,16}:[A-Za-z0-9_-]{20,}$' -or
            $bot.TELEGRAM_OWNER_ID -notmatch '^[1-9][0-9]{0,15}$' -or $bot.TELEGRAM_CHAT_ID -notmatch '^[1-9][0-9]{0,15}$') {
            throw 'Set the bot token and positive numeric owner and private chat IDs.'
        }
        if ($bot.LIFEOS_API_URL -cne 'http://api:8000' -or $bot.LIFEOS_OWNER_TOKEN -cne $api.LIFEOS_OWNER_TOKEN -or
            ($bot.PSObject.Properties.Name -match '^POSTGRES_')) { throw 'Telegram must use the internal owner API.' }
        if ($bot.TELEGRAM_STT_PROVIDER -cnotin @('off','whisper') -or
            ($bot.TELEGRAM_STT_PROVIDER -ceq 'whisper' -and $services.telegram.build.args.LIFEOS_TELEGRAM_WITH_WHISPER -ne '1')) {
            throw 'Select off or build the optional Whisper dependencies before enabling speech recognition.'
        }
    }
}

# Explicit switches take precedence over ambient profile selection.
$env:COMPOSE_PROFILES = ''
if ($Action -in @('Stop','Status','Resources','Logs')) {
    $compose += @('--profile', '*')
} else {
    if ($Automation) { $compose += @('--profile', 'automation') }
    if ($Telegram) { $compose += @('--profile', 'telegram') }
}

switch ($Action) {
    'Validate' { Assert-LocalConfig; Write-Output "Configuration valid for $ProjectName." }
    'Start' {
        Assert-LocalConfig
        [string[]]$build = if ($NoBuild) { '--no-build','--pull','never' } else { '--build' }
        Invoke-Compose up @build -d --wait --wait-timeout 120
        Invoke-Compose ps
    }
    'Stop' { Invoke-Compose stop }
    'Status' { Invoke-Compose ps --all }
    'Logs' { Invoke-Compose logs --no-color --tail 60 }
    'Resources' {
        $ids = @(Invoke-Compose ps -q --status running)
        if ($ids.Count -gt 0) {
            docker stats --no-stream @ids
            if ($LASTEXITCODE -ne 0) { throw 'Could not read container resource usage.' }
        }
        Invoke-Compose images
    }
}
