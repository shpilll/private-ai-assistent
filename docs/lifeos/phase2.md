# LifeOS Phase 2 command and approval API

Existing owner CRUD and strong `If-Match` preconditions carry forward from Phase 1. Phase 2 adds an internal scoped task workflow and an owner API for reviewing and deciding its proposals. Adopt the release through the [Phase 2 upgrade runbook](migration-phase2.md).

## Identity, grants and area policy

The HTTP middleware issues the owner context after checking credentials. The backend issues `agent` or `scheduled` contexts with a stable actor identity, a request UUID, and explicit sets of allowed actions and area IDs. Approval execution is bound to the approved proposal and its original scope. HTTP payloads, model output and retrieved documents supply no identity, grants, provenance, or approval. Chat and agent tools still list tasks and projects and search knowledge. Note and document CRUD remains available through the owner API. RAG continues to read the knowledge index, and the indexing worker continues to maintain it.

| Registered task command | L0 | L1 | L2 |
| --- | --- | --- | --- |
| Create in `todo` or `inbox` with no deadline, deferral or waiting reason | Deny | Owner proposal | Apply directly |
| Create in `todo` or `inbox` with a deadline, deferral or waiting reason | Deny | Owner proposal | Owner proposal |
| Update a task within its current effective area or delete a task | Deny | Owner proposal | Owner proposal |
| Other creation status, move out of the current effective area, or change areas, goals, projects, plans or memory | Deny | Deny | Deny |

Each scoped command must resolve to one active area covered by the actor's area grant and must match its action grant. Area resolution follows the task, its directly linked goal, its project and the project's goal. If linked areas conflict, validation fails. A missing effective area, inactive area or absent grant denies the command. Strategic priority affects neither permission nor approval. Task links can change through a proposal only if the task retains its effective area.

## Submit from trusted backend code

Use a fresh SQLAlchemy `Session` with `ProposalService.submit(action, context=..., target_id=..., values=..., reason=...)`. Keep the request UUID in the calling workflow so a retry uses the same issued identity and input. `CoreService.apply(command, context, if_match=...)` accepts only authenticated owner contexts. Scoped effects go through `ProposalService.submit` and proposal effects go through `ProposalService.decide` with the authenticated owner context.

```python
from app.approvals.service import ProposalService
from app.policy import Action, Origin, issue_scoped_context

# These values come from the backend workflow's identity, grants and request state.
context = issue_scoped_context(
    origin=Origin.SCHEDULED,
    actor="weekly-practice",
    allowed_actions={Action.TASK_CREATE},
    allowed_area_ids={granted_area_id},
    request_id=workflow_request_id,
)
result = ProposalService(session).submit(
    Action.TASK_CREATE,
    context=context,
    values={"title": "Review SQL joins", "category_id": granted_area_id},
    reason="Weekly practice",
)
```

| Command | Accepted mutation fields |
| --- | --- |
| `task_create` | `title` (required), `description`, `category_id`, `project_id`, `goal_id`, `status`, `priority`, `due_date`, `due_at`, `estimated_minutes`, `deferred_until`, `waiting_reason`. No target ID. `status` defaults to `todo` and scoped creation accepts `todo` or `inbox`. |
| `task_update` | The same fields, all optional. Supply the existing task ID as `target_id`. Null clears a nullable link, date or optional detail. |
| `task_delete` | Supply `target_id` and omit `values` or pass `{}`. |

`due_date` is date-only. `due_at` and `deferred_until` require exact timestamps with an offset. A non-null `due_date`, `due_at`, `deferred_until` or `waiting_reason` makes creation sensitive. `reason` is trimmed and limited to 500 characters. Supply a reason that explains why the change is proposed. A new approval-required submission with a missing or blank reason returns 422. Direct L2 effects may omit it, and previously stored blank reasons remain valid for exact replays and decisions. Field validation rejects extras, including client-written source, version and timestamps. The workflow service rejects an unregistered operation or denied policy with 403. Internal callers receive the core validation, missing record or invalid reference error when the command fails those checks.

`SubmissionResult` is `applied` with a task ID for a direct effect or active-task match, or `pending` with a proposal UUID. Receipts key submissions by `(origin, request UUID)` and compare the normalized operation, target, validated payload, reason, actor and grants. An exact retry returns the saved submission result even after the task has changed or the proposal has been decided. Conflicting reuse returns 409. Fetch the proposal to read its current decision.

Scoped creation also deduplicates equivalent active tasks across request UUIDs. The key uses origin, actor, resolved area, directly linked project and goal IDs, and the title after NFKC normalization, case folding and whitespace collapse. Other fields, including deadlines and description, do not affect this key. An authorized direct L2 request reuses a matching active task whose current area still matches. Done, cancelled, deleted, moved and invalidly linked tasks do not block a new one. An approval-required submission can still create a proposal, but a matching active task makes its approval conflict. Owner-direct creations are independent of this deduplication.

## Review and decide as owner

| Method and path | Behavior |
| --- | --- |
| `GET /api/proposals` | List newest first. `offset` defaults to 0 and `limit` defaults to 50, with a maximum of 200. |
| `GET /api/proposals/{id}` | Read the proposal by UUID. |
| `POST /api/proposals/{id}/approve` | Apply the stored command if it still passes validation and approval checks. |
| `POST /api/proposals/{id}/reject` | Reject a pending proposal without applying its command. |

Use the owner bearer credential or Basic authentication as `owner`. A Basic-authenticated decision requires a same-origin request. The body may be omitted, JSON `null`, or an empty JSON object (`{}`). A JSON object with fields or any other JSON value returns 422. The owner reviews the stored operation, target, area, payload and reason before choosing a decision. For example, set `proposal_id` to a UUID returned by the list. `curl` prompts for the owner password.

```sh
base_url=http://127.0.0.1:8000
proposal_id='<proposal-uuid>'
curl --user owner "$base_url/api/proposals?limit=20"
curl --user owner "$base_url/api/proposals/$proposal_id"
curl --user owner -X POST -H "Origin: $base_url" \
  "$base_url/api/proposals/$proposal_id/approve"
# To reject instead, use /reject in place of /approve after reviewing the proposal.
```

The view includes `id`, `operation`, `target_id`, `area_id`, `payload`, `reason`, `origin`, `status`, `created_at`, `expires_at`, `decided_at`, and `result`. For an approved task proposal, `result` contains `{"task_id": ...}`, including for a deletion. Backend actor identity, grants and dependency versions stay internal. The same routes also serve [Phase 3 plan proposals](phase3.md#plans-and-approvals).

| Response | Meaning |
| --- | --- |
| `200` | Read or list succeeded. A decision succeeded or repeats the same saved `approved` or `rejected` choice. |
| `401` / `403` | Owner authentication failed or a Basic-authenticated write failed the origin check. |
| `404` / `422` | Proposal UUID is unknown, or a request parameter or decision body is invalid, respectively. |
| `409` | The stored view reflects expiry, a conflict, or a previously saved opposite decision. Review current state and submit a fresh scoped request when appropriate. |

Proposals start `pending` and expire after ten minutes. Reads display overdue pending proposals as `expired` without writing. A decision records a terminal status and time. Approval rechecks the stored snapshot, original grants against live area policy, current and prospective dependency row versions, and scoped creation deduplication. Changes to the target, area, or linked project or goal can invalidate a pending approval. Each UUID can reach only one terminal decision.

## Transactions and limits

Submissions and decisions each own one transaction and take the shared PostgreSQL core advisory lock before reading receipts, proposal state or dependencies. Approval locks the proposal row before applying against the locked task. Task effects, status history, the approval result and audit commit together. Direct scoped effects and receipts also commit together. Unexpected database failures roll back the transaction so the request or decision can be retried. PostgreSQL rejects updates, deletes, and truncation of the audit table. The audit contains the request UUID, origin, actor class, registered operation, object type and ID, generic result and timestamp. It excludes payloads, proposal reasons, actor names and error text. Declined, expired and conflicting decisions are recorded as proposal state.

The owner API offers review and decisions. Scoped submission is an application interface for trusted backend callers. Phase 2 provides no job runner, model write tools or proposal UI. The shared lock serializes core writes for this single-owner installation. Direct SQL writers are outside the application lock and policy contract.
