# Owner core API

`categories` is the compatible API/storage name for life areas. An area has strategic_priority (1–5, default 3), autonomy_level (L0/L1/L2, default L0), and active (default true). These are stored policy settings, not an automation engine. No scheduler or autonomous permission is enabled here.

Goals describe outcomes with success_criteria and an optional date-only target_date. Projects organize work and may link to a goal. Their statuses are active, done, cancelled. Tasks may have no area, goal, or project. Existing names, title/description defaults, task todo/normal defaults, and date-only due_date remain supported. Task statuses are inbox, todo, in_progress, waiting, deferred, done, cancelled; priorities are critical, high, normal, low.

An effective area is the union of non-null areas on a record and its linked ancestors: task → project → goal and task → goal. That union must contain at most one area. Missing areas are permitted; linking does not copy or silently reassign category_id. Parent edits validate affected descendants. Legacy inconsistent links remain readable and allow unrelated title/status edits; relevant link changes must restore consistency. Notes and documents retain their existing CRUD semantics.

Use the existing authenticated `/api/categories`, `/api/goals`, `/api/projects`, and `/api/tasks` endpoints for POST/list GET/item GET/PATCH/DELETE. No LLM is required. Explicit null is accepted only for nullable fields. Unknown fields and client-written task metadata are rejected. due_at and deferred_until require timezone-aware exact timestamps; date-only input does not imply a time. due_date and due_at are independent optional fields, with no automatic conversion or guessed timezone. estimated_minutes is a positive integer; waiting_reason is optional text. No status-dependent deadline or waiting-reason rule is imposed in Phase 1.

Task source, version, created_at, updated_at, and completed_at are server-owned. New direct tasks use owner_direct; legacy_unknown and null historical timestamps remain truthful. Real task edits increment version and update updated_at; no-op PATCH does neither. Status transitions append one compact history row atomically. Entering done records completed_at; leaving done clears it. Creating a done task records completion without inventing a preceding status transition. Confirmed parent deletion clears direct task links and updates their version/time atomically. History is internal persistence in this phase, not a separate public endpoint.

## Explicit confirmation compatibility change

All core DELETE requests, every goal PATCH, and category PATCH containing strategic_priority, autonomy_level, or active require explicit owner confirmation. active is policy-sensitive because deactivation changes area participation. Ordinary task/project edits and area title edits remain direct.

1. GET the item and inspect its current representation. The response includes a strong, quoted ETag.
2. After an explicit owner decision, send that exact ETag in If-Match with the intended PATCH or DELETE.

GET is read-only and does not approve anything. A missing header returns 428. Stale, weak, wildcard, multi-value, malformed, or another record's tag returns 412. A missing resource returns 404. Failed operations do not mutate data. Clients must not automatically fetch and replay tags to bypass the owner decision. This intentionally changes older clients that delete or edit goals without confirmation.

The legacy web editor loads the current item when you open it. Saving a goal or confirming a core deletion uses that item's ETag. If the record changes before you act, close and reopen the editor to review the current record and decide again.

## Shared application interface

`CoreService(session, Model)` supports `list(offset, limit)`, `get(id)`, `create(values)`, `update(id, values, if_match=None)`, and `delete(id, if_match=None)`. Supported models are Category, Goal, Project, Task. Input validation is shared with HTTP schemas. `resource_etag(row)` constructs the validator for an item read. Mutations commit one transaction; failed mutations roll back. Adapters must not pass owner authorization implicitly or synthesize confirmations.

The shared service serializes core commands with one PostgreSQL transaction advisory lock, acquired before reading linked state, plus row locking for updates and deletes. This also protects against child insertions concurrent with parent edits. It trades write throughput for a simple correct graph check; validations currently read the small core graph. New adapters must use this service for core commands. Chat and agent tools share `CoreService` for task and project listing. Direct owner HTTP commands perform core mutations. The legacy task deletion decision endpoint only resolves requests already stored before upgrade, and approval requires an authenticated owner and the unchanged task version. Generic `Records` serves non-core repositories. Direct SQL writers are outside this application-layer lock contract.
