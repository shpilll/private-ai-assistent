# LifeOS Phase 7 implementation plan

**Goal:** Add an optional Telegram bot for manual workflows, typed assistant previews, voice input, and Phase 6 notifications.
**Architecture:** A single aiogram long-poll process talks to the authenticated FastAPI service. A private SQLite volume stores adapter receipts and expiring buttons. PostgreSQL remains the source of truth for business data and outbox delivery.
**Spec:** Owner request “LifeOS Phase 7 — Telegram Bot & Voice”, AGENTS.md, and PROJECT_STATE.md. Baseline `3394307`, revision `0020_scheduled_plan_proposals`.

## Global constraints

- Original `AI-ass` checkout on `dev`, no extra worktree or branch. Use disposable Compose and mock Telegram, STT and model I/O. Keep private files, `.env`, owner database and `master` outside the work. Controller alone publishes to `origin/dev`. No Phase 8.
- Owner user ID and private chat ID must both match on every accepted update, before local state or network operations. Callback must belong to an accessible bot message in that same private chat. Fail closed. Keep all credentials in environment and out of logs, documents and command responses. Bot has no business database connection.
- Apply targeted TDD and independent review to the critical stages below. Retain the existing API command receipts, policy, approvals and workflow seals. Use a single managed polling instance and bound adapter delays, content and persisted state.

### Task 1: Trusted ingress, duplicate updates and exact confirmations (critical)

- Implement `backend/app/telegram` adapter boundary. Strict numeric owner/chat configuration, private-chat check for messages and callbacks, safe backend client, persisted SQLite update receipts and opaque expiring callback tokens. No writes or reads before authorization. The bot itself receives Telegram updates only through outbound polling.
- Expose a clear framework-neutral handler interface for manual and voice stages. Store a bounded exact intent before a mutation and reuse it across retries. Each mutation uses existing idempotent structured owner commands with stable UUIDs or the repeat-safe proposal decision/set-settings contracts. Bind a button to the invoking owner/chat, the sent bot message, the action/decision and exact server precondition. Serialize handling and use SQLite transactions for state. Avoid durable ordinary chat/audio. Short-lived typed action previews are the only model-generated payloads retained for confirmations. Terminal replays produce no new effects.
- Add compatible optional strong `If-Match` to existing proposal decision endpoints, exposing a version on owner `GET /api/proposals/{id}`. Check in the existing decision transaction/locks using the sealed proposal identity. Preserve existing HTTP callers and exact terminal replay. A stale dependency still returns the established conflict without mutation.
- Prove unauthorized, duplicate, stale and substituted callbacks, crash/restart replay and exact command payload using mocks, and exercise the real PostgreSQL proposal decision boundary. Scope commit and independent review. Write concise interface handoff to ignored workspace.

### Task 2: Long polling, manual workflows and AI (medium)

- Use aiogram 3 for single-process long polling and typed message/download/send operations. An optional Compose `telegram` profile runs a bot-only image with no DB credentials. Explicit bounded retries for external service failures, generic safe error text, and graceful shutdown. Persist adapter receipts in a named bot-only volume. Tests use mock Telegram.
- Russian owner menu and a few commands cover task creation/list/status, today plan/calendar, inbox/proposals, exact approve/reject, timer start/stop, analytics and learning, stored reports and file exports. Reuse typed commands for task/timer writes and explicit versioned controls for settings. Schedule and disable proactive notifications using Phase 6 settings and an independent Telegram delivery switch.
- Use `/api/agent/run` explicit conversation/query/auto/command modes. Plain text defaults to auto. Show each concrete typed action (including affected values) before presenting a message-bound confirmation. Confirm only stored action data, then offer existing owner proposal decisions when needed. Model/API failure leaves manual actions usable. Test no-key and mock proposed actions. Preserve transient chat behavior.

### Task 3: Optional local voice (medium)

- Telegram voice metadata and actual downloaded bytes/duration are bounded. Limit concurrent processing, enforce time budgets for download and transcribe, convert to text, and use the exact text-assistant entry point. Run optional faster-whisper CPU int8 multilingual provider in a cancellable child process with bounded duration and no automatic paid/external API. Validate decoded duration before transcribing. Use local model files and clean temporary files on all paths. Build dependencies only when requested. Mock STT/Telegram success and failure with Russian transcript, oversized audio, timeout and cleanup. Text remains available without STT.

### Task 4: Telegram outbox delivery (critical)

- Reuse Phase 6 claim/lease/retry and acknowledgement semantics through owner-authenticated HTTP claim and finish endpoints with minimal typed payload. Single transaction per request, exact attempt+lease fence, no open transaction during Telegram send. Keep existing service/test transport behavior, no schema change expected. Unknown or invalid data never becomes executable callback content. Local owner delivery opt-in gates claiming. Acknowledge only successful sends, handle stale and failed claims, and test crash recovery and duplicate external shows without duplicate commands. Map inbox references to real owner actions and Phase 6 reports. Scoped independent review.

### Task 5: Release and handoff

- Compact setup, BotFather, trusted numeric owner/private chat configuration, local STT installation, command examples and at-least-once delivery. Update PROJECT_STATE and roadmap. Record mock versus real service checks. Fresh Docker no-key full regression plus optional bot image verification. On persistent schema change, verify isolated upgrade and rollback. Final risk review, outgoing secret scan, commit, push `origin dev`, verify exact refs and clean tree.
