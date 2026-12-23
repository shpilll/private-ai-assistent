# LifeOS

LifeOS is a personal planning and knowledge assistant for one owner. It combines tasks, a calendar, learning records, activity tracking, and daily planning. Telegram is the day-to-day interface. FastAPI and its authenticated Swagger reference expose the underlying workflows.

The first stable release, `v1.0.0`, passed live acceptance on Windows with Docker Desktop, Telegram, free OpenRouter, and local Whisper. [Release verification](docs/lifeos/phase8-verification.md)

## What you can do

- Organize tasks, areas, goals, projects, events, and availability. Generate a daily plan and approve revisions before activation.
- Ask about tasks or indexed notes and documents, or ask the assistant to prepare an action for review. Explicit commands save information to long-term memory.
- Track actual activity with a timer, keep study and review records, and inspect daily, weekly, or monthly analytics.
- Schedule local-time drafts, reminders, adaptation proposals, and reviews. Browse the inbox and export JSON, CSV, or Markdown.
- Use Telegram commands without a model key. Optional Russian voice input uses local Whisper.

## Architecture and stack

```mermaid
flowchart LR
    Owner -->|private chat| Telegram
    Owner -->|loopback Swagger or client| FastAPI
    Telegram -->|owner API| FastAPI
    FastAPI --> Postgres[(PostgreSQL + pgvector)]
    Indexer --> Postgres
    Automation --> Postgres
    Telegram --> SQLite[(adapter state)]
    Telegram -->|optional voice| Whisper[local faster-whisper]
    FastAPI -->|optional inference| OpenRouter
    Indexer -->|optional embeddings| OpenRouter
```

Python, FastAPI, SQLAlchemy, Alembic, PostgreSQL, pgvector, aiogram, and Docker Compose. Automation and Telegram are opt-in Compose services. PostgreSQL uses an internal Docker network. The owner API binds to IPv4 loopback.

## Quick start on Windows

Install Docker Desktop with Linux containers and PowerShell 7. These commands create a private deployment env file from [.env.example](.env.example) with separate random values for `LIFEOS_OWNER_TOKEN` and `POSTGRES_PASSWORD` on first use. Keep a stable Compose project name for each installation.

```powershell
$privateDir = Join-Path $env:LOCALAPPDATA 'LifeOS'
New-Item -ItemType Directory -Force -Path $privateDir | Out-Null
$envFile = Join-Path $privateDir 'deployment.env'
if (!(Test-Path -LiteralPath $envFile)) {
    $ownerToken = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
    $dbPassword = [Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))
    (Get-Content .env.example -Raw) `
        -replace '(?m)^LIFEOS_OWNER_TOKEN=.*$', "LIFEOS_OWNER_TOKEN=$ownerToken" `
        -replace '(?m)^POSTGRES_PASSWORD=.*$', "POSTGRES_PASSWORD=$dbPassword" |
        Set-Content -LiteralPath $envFile -Encoding utf8
}
pwsh -File ops/lifeos.ps1 -Action Validate -ProjectName lifeos-local -EnvFile $envFile
pwsh -File ops/lifeos.ps1 -Action Start -ProjectName lifeos-local -EnvFile $envFile
pwsh -File ops/lifeos.ps1 -Action Status -ProjectName lifeos-local -EnvFile $envFile
```

Open [Swagger](http://127.0.0.1:8000/docs) with username `owner` and the owner token as the password. API clients can use an `Authorization: Bearer` header. The [local operations guide](docs/lifeos/local-operations.md) covers first run, service profiles, diagnostics, and startup at sign-in.

### Telegram, models, and voice

- Create a bot with BotFather. Enter `TELEGRAM_BOT_TOKEN`, `TELEGRAM_OWNER_ID`, and `TELEGRAM_CHAT_ID`, then add `-Telegram` to the launch command. Send `/start` in the allowed private chat. [Telegram setup](docs/lifeos/phase7.md#set-up-the-bot)
- Use the persistent menu for today, tasks, task creation and the calendar. You can also type or speak a request in Russian and review the proposed action before applying it. [Telegram workflows](docs/lifeos/phase7.md#use-lifeos-from-telegram)
- Add `OPENROUTER_API_KEY` for inference. Use `openrouter/free` or a named `:free` chat model and a compatible `:free` embedding model. The local launcher validates this selection. [Free model router](https://openrouter.ai/docs/cookbook/get-started/free-models-router-playground)
- Enable local Whisper by building the optional dependencies and mounting a multilingual model folder. [Voice setup](docs/lifeos/phase7.md#optional-voice-input)
- Set the owner timezone and choose a schedule before starting the `-Automation` profile. Enable Telegram delivery separately with `/notify on`. [Automation setup](docs/lifeos/phase6.md#run-the-worker)

| Telegram command | Use |
| --- | --- |
| `/start`, `/tasks`, `/today` | Open the menu, tasks, or today's plan and calendar |
| `/add <title>`, `/status <id> done` | Create or complete a task |
| `/pending`, `/inbox` | Review proposed actions or notifications |
| `/timer start <task_id>`, `/timer stop` | Record time |
| `/stats week`, `/learning`, `/reports` | Inspect progress and stored reports |
| `/export tasks csv`, `/ai query <text>` | Download data or ask the assistant |

## Backup and recovery

Use `ops/backup.ps1` to snapshot PostgreSQL, Telegram state when present, and portable deployment settings in a private directory. Use `ops/restore.ps1` to verify the snapshot and recover into a fresh, explicitly named project. Keep deployment credentials separately and follow the [backup, update, and rollback runbook](docs/lifeos/local-operations.md#backup-and-recovery).

## Documentation and roadmap

- [Local operations, first run, and seven-day pilot](docs/lifeos/local-operations.md)
- [Owner API](docs/lifeos/core.md), [assistant and memory](docs/lifeos/phase4.md), [automation and analytics](docs/lifeos/phase6.md), and [Telegram](docs/lifeos/phase7.md)
- [API workflows outside the Telegram menu](docs/lifeos/local-operations.md#api-workflows), [Phase 8 verification](docs/lifeos/phase8-verification.md), and [Phase 8.1 Telegram verification](docs/lifeos/phase8-1-verification.md)
- [Roadmap](docs/ROADMAP.md). Phase 8 covers local operations. Phase 9 covers controlled research. The Telegram Mini App is Phase 10.

Development and release gates are in [AGENTS.md](AGENTS.md) and [PROJECT_STATE.md](PROJECT_STATE.md).
