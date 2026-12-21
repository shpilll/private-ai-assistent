# LifeOS Phase 8 implementation plan

**Goal** — prepare the API and Telegram-first LifeOS for daily use on Windows Docker Desktop. Remove the legacy web client while preserving existing API and data. Baseline `f8b7efa`, PostgreSQL head `0020_scheduled_plan_proposals`.

## Global constraints

- Use the original checkout on `dev`, named synthetic Compose projects, and explicit env files. Preserve the active owner installation and data. The owner authorizes a history-preserving `master` promotion and `v1.0.0` only after all required gates. Missing live Telegram verification leaves publication on `dev`. Keep Phase 9 and Phase 10 out of this phase.
- Run scoped tests and independent review for backup/restore and the deployment trust boundary. Run one fresh full no-key regression before publication. Keep private config and deployment artifacts outside Git.

### Task 1: Validated backup, retention and fresh restore (critical)

- Implement explicit PowerShell 7 `ops/backup.ps1` and `ops/restore.ps1` interfaces for a named project and a private external directory. Back up PostgreSQL custom archive, present Telegram SQLite state with a consistent read, and portable non-secret deployment config. Hash fixed files, record schema and version, stage atomically, verify before restore, and apply opt-in retention only to verified snapshots belonging to this project. A restore initializes a distinct, empty explicitly named project and leaves existing data intact on failure. Preserve container/volume identity and avoid credential disclosure. Cover failure tests and isolated real restore with synthetic rows, timer, and Telegram state. Independent review.

### Task 2: Local operations and remove the React client

- Local launcher with explicit env/project validation, optional profiles, bounded logs, restart policy, loopback/API policy, readiness and concise diagnostics. Record supported startup and periodic scheduling through Docker Desktop and Task Scheduler. Keep existing service profiles and environment compatibility for developer Compose.
- Remove tracked React/TypeScript source, preview images, static mount, frontend image build contexts and related CI tests. Preserve Swagger, chat/knowledge/RAG APIs and owner data. Inventory API-only features for documentation. Test auth, readiness and business roundtrips without static UI.

### Task 3: Verification, recovery runbook and pilot

- Document setup, resources, first-run steps, clean upgrade/recovery and seven-day pilot with separate technical, live, and pilot statuses. Rewrite README for API and Telegram. Update project state, workflow and roadmap. On isolated Docker verify no-key regression, database and SQLite restore, container recovery, stale automation, timer and Telegram replay. Measure CPU/RAM/disk, and check optional Whisper separately where possible. Use configured free model only for a bounded synthetic probe. Distinguish mocks and real service checks.
- Final risk review and outgoing secret scan. Commit and push verified `dev`; promote only with live Telegram acceptance and all other required checks. Verify exact refs and clean original checkout.
