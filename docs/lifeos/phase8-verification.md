# Phase 8 verification

## Runtime and data

All 430 tests passed in 272.726 seconds on a fresh no-key Docker Compose stand at `0020_scheduled_plan_proposals`. The candidate API image was `sha256:4ca169e3917c8728651640b9500a6acc069acb411ef79f02d3e8ce92b445e5b7`. The retired React build test was removed from the Phase 7 suite. Authenticated Swagger, OpenAPI and existing knowledge and chat routes remained reachable. The retired HTML entry point returned 404.

A project-scoped stop and restart recreated the API container and retained its database volume. The original task, exact command receipt, active timer, approved plan and learning evidence remained readable. The automation worker skipped an expired job and the delivery API skipped its expired notice. A Docker Desktop or PC restart is a pilot check.

A separate synthetic backup/restoration rehearsal restored a PostgreSQL task and active timer alongside Telegram SQLite state and its delivery preference. Normal Compose startup reused the restored database container and volume. Verification covered hash, path and target refusal, retention, private staging cleanup, and stable Compose inputs after caller-file edits. The pinned Phase 7 API image also served the task and active timer from an independent restore at `0020_scheduled_plan_proposals`.

## Integrations

- **Mock Telegram and STT** — 35 tests in the bot image with networking disabled. Authorization, restart and update receipts, confirmations, polling, file handling, and mocked Russian input were exercised. An isolated restore also checked Telegram SQLite state.
- **Live OpenRouter** — `openrouter/free` returned the requested marker in a direct synthetic request and through the owner API in `conversation` mode. The conversation left memory untouched. A separate explicit typed save command created one synthetic fact in the isolated database.
- **Local Whisper inference** — multilingual `tiny`, CPU int8, processed a synthetic Russian Ogg/Opus message in the isolated optional image. The cold subprocess took 15.17 seconds and peaked at 296.2 MiB. The downloaded model files occupied 74.6 MiB.

## Resource snapshot

Docker Desktop exposed 12 CPUs and 11.61 GiB. One idle snapshot used 105.3 MiB for API, 25.6 MiB for PostgreSQL, 63.2 MiB for the indexer, and 61.5 MiB for automation. Sampled CPU was 0.24%, 0.04%, 0.00%, and 0.00% respectively. The mock idle poller used 183.8 MiB and sampled 0.00% CPU. The synthetic PostgreSQL data directory occupied 48.3 MiB. Docker image metadata reported 66.5 MiB for API, 154.9 MiB for pgvector, and 71.9 MiB for the text bot. These are isolated samples. Use the launcher and Docker Desktop for the owner's dataset, real workload, and local disk allocation.

## Live acceptance

On 2026-12-23 the owner exercised the real Telegram bot on Windows Docker Desktop with candidate `c564461`. The automated results above cover the same application code. Live acceptance added the following checks.

- The owner received the start menu, listed tasks, created and completed a test task, started and stopped its timer, and opened the day calendar. The fresh deployment needed an IANA timezone before the calendar could load.
- A Compose stop and start preserved the task, active timer ID and start time, and Telegram update receipts. The owner could still inspect and stop the timer in Telegram after restart.
- The bot answered a read-only request using the free OpenRouter configuration and showed a typed task creation preview. The owner confirmed the action through Telegram, and the task appeared once in PostgreSQL.
- A Russian voice message sent through Telegram produced a relevant answer using local multilingual Whisper `tiny` and the assistant. Two short recordings first elicited clarification. Voice recognition quality remains a pilot observation.
- Telegram displayed a calendar reminder and the outbox recorded successful delivery on its first attempt. The original automation settings were restored and the test event was cancelled afterward.
- The bot delivered a CSV file. Its comma delimiter, UTF-8 Cyrillic title, and completed task status were verified. Excel required explicit text import for the local regional settings. [CSV import instructions](local-operations.md#first-run)

Technical and live acceptance passed for `v1.0.0`. The owner's local deployment is running. The seven-day pilot remains pending. [Local operations and pilot](local-operations.md)
