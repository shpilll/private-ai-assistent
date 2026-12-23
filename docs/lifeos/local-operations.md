# Local operations on Windows

## First run

1. Start Docker Desktop in Linux container mode. Use PowerShell 7. Copy [.env.example](../../.env.example) to a private per-user folder such as `%LOCALAPPDATA%\LifeOS\deployment.env`. Restrict access to your Windows account and keep the file out of Git and shared folders. Generate separate random values for `LIFEOS_OWNER_TOKEN` and `POSTGRES_PASSWORD`. PowerShell can generate each with `[Convert]::ToHexString([Security.Cryptography.RandomNumberGenerator]::GetBytes(32))`.
2. Pick a stable Compose project name. Run the `Validate`, `Start`, and `Status` commands in the [README](../../README.md#quick-start-on-windows). For an existing installation, use its project and database credentials after making a verified backup. A new project creates separate volumes.
3. Configure the [Telegram bot, owner ID and private chat ID](phase7.md#set-up-the-bot). Add `-Telegram` when starting. Run only one poller per token.
4. With the LLM key blank, use `/start`, `/add`, `/tasks`, `/status`, and `/timer` in the private chat. Inspect the same records in authenticated [Swagger](http://127.0.0.1:8000/docs). The calendar command `/today` requires the time zone in step 8.
5. Add an OpenRouter key when ready for model-assisted actions. Choose `openrouter/free` or an explicit chat ID ending in `:free`. Choose a `:free` embedding model that returns 1,536 dimensions and supports the configured index. Availability and rate limits vary. The launcher checks the free-model selection. [Free router](https://openrouter.ai/docs/cookbook/get-started/free-models-router-playground)
6. To enable Russian voice input, follow the [local Whisper setup](phase7.md#optional-voice-input). Pass its Compose override to `Start` with `-OverrideFile`. CPU with int8 computation is the default for this profile.
7. Create your areas, priorities, and links in `/api/categories`, `/api/goals`, and `/api/projects`. The [owner API](core.md) describes link and confirmation rules.
8. Set your IANA timezone through the versioned `/api/schedule/settings` endpoint, then check `/today` in Telegram. This determines calendar days, reminders, and report boundaries. [Scheduling API](phase3.md)
9. Choose the [automation schedule](phase6.md), then start with `-Automation`. Check `/schedule` and enable automation explicitly when ready.
10. Run `/notify on` to allow outbound Telegram delivery. `/notify off` pauses delivery. `/inbox` is available in both states.

To open an exported CSV in Excel, use **Data → From Text/CSV**, then select **UTF-8** and **comma** as the delimiter.

## Lifecycle and diagnosis

Use the same `-ProjectName`, `-EnvFile`, and applicable `-OverrideFile` on every command. `Stop` stops the project and preserves its volumes. To change the running profiles, run `Stop` and then `Start` with the desired switches. `Start` supports `-NoBuild` to reuse available images. `LIFEOS_RESTART_POLICY` sets the database, API and worker policy. `LIFEOS_TELEGRAM_RESTART_POLICY` controls the bot separately. The defaults are `unless-stopped` for the core and workers, and `on-failure:3` for Telegram. For optional startup when signing in, enable Docker Desktop's startup setting and configure `unless-stopped` for the services you want to resume. An explicitly stopped service can be started again through the launcher. [Docker Desktop settings](https://docs.docker.com/desktop/settings-and-maintenance/settings/) · [Compose restart policies](https://docs.docker.com/reference/compose-file/services/#restart)

| Check | Where to look |
| --- | --- |
| Containers and dependency readiness | `-Action Status`, `/health/live`, `/health/ready`, and PostgreSQL's container health. The API readiness check includes database access and pgvector. |
| Logs and errors | `-Action Logs`. API access logs are disabled. The bot reports safe summaries for Telegram, provider, and STT failures. Review messages in the private chat. |
| Automation and reminders | Owner GET `/api/automation/jobs`, `/api/notifications`, and `/api/automation/settings`, or Telegram `/inbox` and `/schedule`. |
| CPU, RAM, and images | `-Action Resources` gives a Docker stats snapshot and image sizes. Use Docker Desktop or `docker system df` for overall usage. Whisper can add burst CPU/RAM during a transcription. |
| Backup freshness | Check the newest published snapshot's manifest and last successful Task Scheduler run. Verify it by rehearsing a restore. |

Docker rotates each service log at `LIFEOS_LOG_MAX_SIZE` and retains `LIFEOS_LOG_MAX_FILES`. Defaults are `10m` and `3`. API and worker containers are project-local, and the API's published port is loopback-only. After sleep or shutdown, the existing worker rechecks schedule windows, expires stale occurrences, and uses durable deduplication. [Docker log rotation](https://docs.docker.com/engine/logging/drivers/json-file/) · [Automation timing and retries](phase6.md#run-the-worker)

## Backup and recovery

Use PowerShell 7.3 or later and an existing private directory outside the repository, under a path controlled by your account. The snapshot contains personal data even when it excludes configuration secrets. Protect it with local account permissions and encrypted storage when taking it off the PC. Keep the actual env file, optional Compose overrides, and local model files in separately protected storage. `deployment.json` preserves portable settings. Supply secret values separately on the new machine. Clear shell overrides when the deployment file should supply all settings.

```powershell
pwsh -File ops/backup.ps1 -ProjectName lifeos-local -EnvFile $envFile -BackupRoot $backupRoot -Keep 7
pwsh -File ops/restore.ps1 -ProjectName lifeos-recovered -EnvFile $recoveryEnv -Snapshot $snapshot
pwsh -File ops/lifeos.ps1 -Action Start -ProjectName lifeos-recovered -EnvFile $recoveryEnv
```

An optional `-OverrideFile` for backup and restore can select the default network's IPv4 subnet when test projects need dedicated address ranges. For periodic backups, add a daily Windows Task Scheduler action that runs `pwsh.exe` under your account. Set its arguments to `-NoProfile -File "<absolute path to ops/backup.ps1>" -ProjectName lifeos-local -EnvFile "<private env path>" -BackupRoot "<private backup directory>" -Keep 7`. Schedule it while Docker Desktop and the source database are available. Keep at least one off-device copy and test it separately.

The backup uses a PostgreSQL custom archive, an optional consistent Telegram SQLite snapshot, and a SHA-256 manifest. Restore checks the archive and initializes only a fresh project. For a strict cutover checkpoint, stop application writers including the bot and workers first and leave PostgreSQL available through the dump. A normal online backup takes consistent snapshots per store. Stop the old Telegram poller before enabling the same bot identity in the restored project. Keep the original project and data while you check readiness, tasks and plans, learning history, the active timer, and Telegram state. Use an alternate `API_PORT` when rehearsing beside a running installation.

### Update and roll back

1. Record the current Git commit, database revision (`docker compose ... exec -T api alembic current`), effective Compose files, and exact running image IDs (`docker compose ... images`). Preserve the API, bot, and database images with `docker image save --output <private-tar> <image-ids-or-tags>` if the rollback must survive image pruning or a machine move. Take a verified backup at a quiet checkpoint.
2. Rehearse the candidate in a fresh project restored from the snapshot. Confirm the schema, API readiness, manual workflows, and Telegram state before the production cutover. For an older database revision, follow the [migration runbooks](../../README.md#documentation-and-roadmap) and the [Phase 6 recovery procedure](migration-phase6.md).
3. For the verified deployment project, stop the application services and run `Start` from the candidate checkout with the same env, project and profile choices. Verify its image IDs and health. Retain the prior snapshots.
4. To roll back at the same PostgreSQL revision, keep the candidate's volumes for inspection and restore the pre-update snapshot into a fresh recovery project. Use `docker image load --input <private-tar>` when needed. Keep the compatible pgvector image used for the restore. Apply a local Compose image override for `api`, `indexer`, `automation`, and `telegram` that references the pinned prior application tags, then use `Start -NoBuild`. For earlier schema revisions follow the corresponding migration recovery runbook. Verify exact image IDs, schema and owner reads before switching the loopback port and starting the one Telegram poller. Reconcile writes made after the snapshot.

## API workflows

The legacy React application was retired. Existing tasks, notes, documents, archived chats, and history continue to use PostgreSQL. These former web workflows are available through the authenticated Swagger reference or API clients.

| Former web workflow | Current endpoint |
| --- | --- |
| Browse archived conversations, create a named chat, and stream its turns with retrieved source details | `/api/chats`, `/api/chats/{id}/messages`, `/api/rag/search`, `/api/rag/ask` |
| Browse, create, edit, or delete knowledge notes and manage their search index | `/api/notes`, including versioned writes and index routes |
| Upload or replace text documents, fetch their text, and rebuild the index | `/api/documents`, `/api/documents/{id}/content`, and index routes |
| Browse and edit projects, goals, and areas with their hierarchy and policy fields | `/api/projects`, `/api/goals`, `/api/categories` |
| Edit task metadata beyond title and status, link tasks, and confirm deletion | `/api/tasks/{id}` and the [owner write contract](core.md) |
| Review pending legacy task-deletion confirmations | `/api/agent/confirmations/{id}`. New proposals are available through Telegram `/pending`. |

Russian Telegram text and voice use the current assistant commands. The [roadmap](../ROADMAP.md) places the Telegram Mini App in Phase 10.

## Seven-day pilot

Keep the pilot notes in a private file. Track the date, action, expected result, observed result, and follow-up for each problem. Restart, backup, model access and usability are separate checks.

| When | Checklist |
| --- | --- |
| Every morning | Open the draft, compare it with real availability, and review any proposal. Check the first reminder. |
| During the day | Create and complete tasks, inspect the calendar, try one voice scheduling request, and verify exact approval. Record work with the timer and log learning evidence. |
| Every evening | Check the report for expected tasks, activity and learning. Note Telegram friction or unavailable integrations. |
| Once during the week | Stop and resume the installation, check an active timer and bot state, inspect the backlog, and rehearse a restore on a separate project. |
| At the end | Compare weekly analytics with the week's notes. Review duplicate or stale notices, latency, CPU/RAM, backup freshness, and usability. Decide which issues need fixing before daily use. |

Track technical verification, first live deployment, and completion of seven actual days as three separate milestones. See [Phase 8 verification](phase8-verification.md) for the recorded release gates.
