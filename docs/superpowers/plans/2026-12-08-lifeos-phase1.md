# LifeOS Phase 1 Implementation Plan

> For agentic workers: use superpowers:subagent-driven-development with independent spec/quality gates.

**Goal:** Secure single-owner deterministic CRUD over the existing data and migrate it in place.
**Architecture:** Keep the modular synchronous FastAPI service, SQLAlchemy and Alembic. Category is the physical Area record. No frontend or RAG rewrite.
**Tech stack:** Python 3.12, PostgreSQL 16/pgvector, Docker Compose, unittest.
**Spec:** Owner-supplied LIFEOS_PROJECT.md (sections 2, 3, 4, 6, 8, 11) and CODEX_PROMPT.md in the primary checkout.

## Global Constraints
- “Preserve existing IDs, rows, vectors and compatible endpoint behavior.”
- “Every agent write goes through policy. Plain chat cannot save memory.”
- “No destructive migration/volume reset/secret disclosure; use isolated test database.”
- Only Phase 1. No generic proposals, scheduler, Telegram, frontend changes, chat TTL implementation or paid calls.
- All work and commits in this worktree only. Every task: failing real test first, focused green, full regression suite, self-review and independent review. Use only a synthetic DB and an ephemeral test owner credential. No .env from primary checkout.
- Baseline project: lifeos-phase1-1208 with --env-file .env.example, API_PORT=0, OPENROUTER_API_KEY empty. Run docker compose --env-file .env.example -p lifeos-phase1-1208 up --build -d --wait then docker compose --env-file .env.example -p lifeos-phase1-1208 exec -T api python -m unittest discover -s tests -v. For rapid focused iteration copy test files to this test container, or use disposable bind mounts. Preserve production data and secrets.

## Review focus
Missing auth configuration, access to docs/static/direct routes; same-name legacy categories and renamed seeds; real upgrade from 0005 and fresh DB; effective area conflicts via either side of links; model attempts to mutate through legacy endpoints or store transcripts.

### Task 1: Single-owner HTTP boundary
**Files:** backend/app/main.py, new backend/app/security.py, compose.yaml, .env.example, .github/workflows/ci.yml, backend/tests/test_* HTTP helpers, README.md.
- [ ] RED: anonymous/wrong/empty config rejected at all personal, docs/OpenAPI and mounted static paths; owner can fetch resources and modify test records. Health exact endpoints stay minimal. Include missing-config fail-closed and login via actual HTTP; never accept URL credentials. Preserve fragmented stream behavior and protect static assets as well.
- [ ] GREEN: centralized HTTP auth before dispatch, single env secret LIFEOS_OWNER_TOKEN in API only, constant-time check. Support Bearer for clients and HTTP Basic (owner as username, same token as password) for the existing browser UI; reject cross-origin unsafe requests using ambient Basic credentials. No frontend edits or secret defaults. Generate ephemeral CI/test token, update tests to explicitly authenticate, retain negative tests. Document owner setup and normal startup/test commands in English. No real secret in logs, shell history, repository or URLs.
- [ ] Verify focused and full suite using the isolated stack. Commit.

### Task 2: Migrate existing core data and seed areas
**Files:** backend/migrations/versions/0006_lifeos_core.py, backend/app/db/models.py, backend/tests/test_lifeos_migration.py, migration runbook. Depends on baseline 0005; serial after Task 1.
- [ ] RED: actual Alembic fresh DB AND seeded 0005 -> head in disposable PostgreSQL; preserve IDs, links, legacy task statuses and priorities, date-only deadlines, notes/documents/vector data, old chat records. Check DB constraints and seed repeatability, owner edits and ambiguous duplicate existing category titles. Reject unsafe downgrade if loss possible. No reset of any database.
- [ ] GREEN: extend categories with strategic_priority 1–5, autonomy_level L0/L1/L2, active. Compatibility defaults for old/custom areas 3/L0/true (provisional). Seed once as migration, use stable idempotence independent of user-editable titles or safe single-run versioned equivalent. Exact seed values: Поиск работы 5 L2; Python Core 4 L2; AI Engineering 4 L2; Университет 5 L1; Магистратура 2 L1; Собственные проекты 3 L1; Личная жизнь 2 L0. Do not silently elevate legacy area policy, merge duplicate rows, reset settings or duplicate seed on repeated upgrade. Document name collision handling.
- [ ] Preserve category_id and existing routes. Extend goals success_criteria/status; projects goal_id/status; tasks statuses inbox/todo/in_progress/waiting/deferred/done/cancelled, priority critical/high/normal/low. Goal/project minimal status choices active/done/cancelled as provisional. Include nullable due_at (aware), estimated_minutes, completed_at, deferred_until and waiting_reason, version and timestamps, source distinguishing legacy unknown from new direct owner; legacy unknown times remain unknown, no invented historical completion. Model a compact task status transition history without raw messages for corrections/reopen. Use compatible server defaults/checks. Keep later phases out.
- [ ] Verify fresh and upgrades, self-review migration and document backup, isolated restore, verification, upgrade and rollback commands in docs/lifeos/migration.md, commit.

### Task 3: Owner core operations and HTTP schemas
**Files:** backend/app/knowledge/schemas.py, backend/app/knowledge/routes.py, new backend/app/knowledge/service.py, backend/app/db/records.py only as needed, backend/tests/test_knowledge.py or test_lifeos_core.py. Depends on Tasks 1/2.
- [ ] RED: authenticated HTTP create/list/read/update/delete categories, goals, projects, tasks without LLM. Preserve old DTO names, defaults, date-only semantics and scope-free tasks. Test invalid explicit fields and status/priority enums, mismatched linked areas on create/patch including parent edits, and close/reopen with atomic compact history; exercise already-stored legacy content. Test time input requires offset for exact deadlines, no invented time. Metadata (source, timestamps, version) is server owned.
- [ ] GREEN: expose Task 2 columns through existing endpoints, use one minimal application layer for core commands and reads usable by later adapters; keep existing unrelated records/repositories working. Validate effective area of tasks/projects/goals in both directions across direct and indirectly linked records; no silent reassignment; ensure concurrency cannot commit conflicting changes. Keep constraints scoped to relevant changes for legacy inconsistent data. Record task status transitions and increment version on real updates in same transaction. Use no scheduler, proposals, generic policy framework or duplicate models.
- [ ] Separate owner confirmation for destructive core DELETE and sensitive core PATCH (goal edits and area priority/policy edits): require an exact current strong resource ETag from the item GET in If-Match, reject missing/stale values (428/412), disallow wildcard and cross-record tags. Lock/recheck and write atomically. Keep ordinary direct edits simple; document the intentional compatibility change for clients. No generic approval records. Notes/documents remain explicit owner CRUD in their existing scope; generic approvals belong to Phase 2.
- [ ] Verify focused and full tests, commit. Describe domain terms and provisional choices for API callers.

### Task 4: Close legacy model write paths
**Files:** backend/app/agent/tools.py, backend/app/agent/service.py, backend/app/agent/routes.py, backend/app/chat/routes.py, backend/tests/test_agent.py, README.md. Depends on Tasks 1/3.
- [ ] RED: ordinary chat and agent receive only read tools (get_tasks, get_projects, search_knowledge). Force disallowed create/update/delete/save_note attempts from scripted model or retrieved instructions, even with owner-authenticated HTTP: no side effects or confirmations. Model read tools for core reuse Task 3 operations. Old history remains readable, existing committed chat turns replay; ordinary new conversation content is not persisted/indexed.
- [ ] GREEN: remove unsafe registrations until scoped policy/approvals exist; no model-supplied principal. Preserve useful read-only stream and regular agent if possible; keep old completed request replay and documented read-only new-turn behavior (no durable new turns or raw transcripts; no need to deduplicate stateless reads). Keep direct owner operations and explicit existing confirmation decisions safe. Keep document/RAG access. Do not implement generic approval or retention jobs. Update misleading examples, document changed contracts and limitations; existing read-only frontend may show transient new turns until refresh.
- [ ] Verify existing rollback/replay guarantees where still applicable and explicitly account for intentional changes in tests/docs. Commit.

## Release gate
Run the final independent branch review from the audited baseline, resolve findings, then verify the built stack and full regression suite on a fresh isolated database and an upgrade from 0005. Report evidence, reviewed commits, safe rollout, intentional compatibility changes, unresolved risks and the next phase. Leave the feature branch local and unmerged.
