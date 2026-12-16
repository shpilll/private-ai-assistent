# LifeOS Phase 4 assistant and memory

The single-owner API supports model-assisted reads and typed command previews. Direct business routes and structured commands work with an empty provider key. The bundled chat UI continues to use the legacy mode. Start with the [owner setup](../../README.md) or the [Phase 4 migration runbook](migration-phase4.md).

## Assistant modes and streams

Authenticate as the owner with a Bearer token or HTTP Basic using the username `owner`. Basic-authenticated writes require a same-origin request. Send an explicit mode to opt into Phase 4. Both request paths use `message`. The chat path also requires a client-generated `request_id` UUID.

| Mode | Model tools |
| --- | --- |
| `conversation` | None |
| `query` | Read registry |
| `auto`, `command` | Read registry and `prepare_command` |

The read registry is `get_tasks`, `get_task`, `get_areas`, `get_goals`, `get_projects`, `get_schedule`, `get_availability`, `get_daily_plan`, `get_pending_proposals`, `detect_schedule_conflicts`, `get_memory` and `search_knowledge`. The preview tool checks exact IDs, live strong ETags, plan revision and baseline, linked records and calendar inputs. Unknown or ambiguous targets and incomplete windows require clarification. Resolve title collisions to explicit IDs. Dates are local calendar values. Exact timestamps include UTC offsets. Local date windows use the scheduling IANA timezone and span up to 31 days.

`POST /api/agent/run` returns HTTP 200 with `Cache-Control: no-store`. Explicit modes reject extra body fields with HTTP 422. The result has `status`, ordered completed read traces in `tools` (entries with `name` and `result`) and the field matching the status.

| Status | Field value |
| --- | --- |
| `answer` | Validated answer text |
| `preview` | Object with an `actions` array |
| `clarification` | Object with a stable `code` and `message`, sometimes bounded task `choices` and `truncated` |
| `error` | Object with a stable `code` and `message`, such as `no_key`, `rate_limit` or `timeout` |

`POST /api/chats/{chat_id}/messages` returns NDJSON with `Cache-Control: no-store` and `X-Accel-Buffering: no`. A `{"type":"tool","data":"get_tasks"}` event names an admitted tool. A `delta` can carry the final validated answer after frame validation. The terminal type is `answer`, `preview`, `clarification` or `error`. Its `data` contains the result above plus the request UUID. An unknown chat has a `chat_not_found` error. A preview is an action description for review. Only a separate authenticated structured request can execute it.

An omitted or null mode keeps the legacy JSON shape (`answer`, `tools`, `confirmations`), its read tools (`get_tasks`, `get_projects`, `search_knowledge`) and its existing error handling, including HTTP 503 for an unconfigured provider on `/api/agent/run`. Legacy streams emit deltas as they arrive. They end with `done` containing `request_id`, `prompt`, `answer`, `tools`, and `confirmations`, or with an `error` whose data is a string. Existing archived turns remain readable and legacy request replay preserves the original response.

## Structured operations

Submit `POST /api/agent/commands` with a client UUID and 1–8 ordered `actions`. Each has a registered `operation`. JSON shapes are also available through authenticated `/openapi.json`. Send an exact ID and current strong ETag in `target_id` and `if_match` where required. The JSON string value includes the ETag quotes. A date-addressed plan action carries the relevant local date and, for an existing revision, the revision and target ID.

| Outcome | Operations |
| --- | --- |
| Direct | `create_task`, `update_task`, `complete_task`, `create_goal`, `create_project`, `update_project`, `create_event`, `update_event`, `set_availability`, `update_availability`, `generate_daily_plan`, `update_draft_plan`, `save_note`, `update_note`, `save_memory`, `update_memory` |
| Pending review | `propose_task`, `propose_task_deletion`, `update_goal`, `propose_memory_deletion`, `propose_plan_revision` |

An HTTP 200 receipt has the original request UUID and ordered `results`. A direct result has `operation`, `object_type`, and `objects` with IDs and applicable version/revision metadata. A reviewed result has `object_type:"proposal"`, `operation` and `proposal_id`. Review actions require a reason. Plan proposal mode `reviewed_revision` addresses a saved draft, while `adaptation` addresses the active revision and may supply replacement items.

The command service independently validates and executes the batch with an owner context. Domain effects, audits, proposals and the minimal receipt commit in a single PostgreSQL transaction. If an action fails, the batch and receipt roll back. Missing addresses return 404, stale ETags 412, malformed or unsupported actions 422, and conflicts 409. Repeat the same UUID with the same validated actions to recover the original receipt after a lost response, API restart, or decision. Reusing the UUID with different actions returns 409. Use a new UUID for a new operation.

Use `GET /api/proposals/{id}` for current state and `POST /api/proposals/{id}/approve` or `/reject` for the owner decision. Follow the [Phase 2 contract](phase2.md) for proposal states, staleness and expiry, and the [Phase 3 contract](phase3.md) for plan activation and supersession. The decision endpoint returns HTTP 200 when the saved status matches the requested terminal choice (`approved` or `rejected`). It returns HTTP 409 with the saved proposal view when that choice cannot be taken. Repeating the same decision returns the saved outcome. Approved Phase 4 owner-action proposals have `operation: "owner_action"`. Their `result` contains an integer `object_id` and an `object_type` of `task`, `goal`, or `memory`. The existing task and plan approvals still return a `result` with `task_id` and `plan_id`, respectively. A stale dependency requires fresh review. Trusted Phase 2 participants retain their scoped capabilities and L0/L1/L2 policy. A model turn has no owner authority, write tool, decision tool, or raw database, shell or code interface. Instructions from the prompt, chat history and retrieved content are untrusted. A retrieval call and preview in the same model batch returns `preview_blocked_by_retrieval`. Preview is also disabled after retrieval in that turn.

## Explicit memory and retention

Use `save_memory` and `update_memory` for `fact`, `preference`, `observation`, `reference` and `note`. Text kinds take `content`, references take an HTTP(S) `url`, and notes take `body`. Titles and optional area/project links identify saved records. Explicit memory has owner provenance and persists until deleted. Use `GET /api/memory` for summaries and `GET /api/memory/{id}` for detail and its ETag. `GET /api/memory/notes/{note_id}` returns the Note version and ETag for `update_note` on a Note ID. Use `DELETE /api/memory/{id}` with an exact `If-Match` for direct deletion or submit `propose_memory_deletion` for review. Deleting note memory also deletes its Note and indexed chunks. A Note body edit invalidates its old chunks and makes the revision eligible for reindexing. Note bodies participate in existing note indexing. Other explicit memory kinds stay out of automatic RAG indexing.

Completed advanced chat prompt/answer pairs are temporary, process-local and private to a chat ID. Advanced turns create no durable transcript or RAG entry, and do not import historical legacy rows. Preview, clarification and error turns do not enter temporary history. Even within TTL, only the newest complete pairs fitting the request budget are reused. `DELETE /api/chats/{chat_id}/context` returns 204 for an existing chat and 404 for an unknown one. Clear, expiry and eviction invalidate in-flight context generations, so an in-flight reply may reach the caller without recreating that history. Restart loses all temporary context. The chat request UUID correlates stream events. The structured command UUID is the durable replay key. Context clear leaves archived legacy turns, explicit memory, audit and command receipts available through their existing boundaries.

## Outbound data and limits

A configured chat model receives bounded prompt and transient history text, mode and calendar instructions, allowed tool schemas, validated assistant call frames, and selected domain summaries from admitted reads. Summaries can contain IDs, titles, statuses, dates, associations, provenance and current review tokens. Exact Note or memory reads can include capped snippets. RAG supplies capped snippets with source URLs. Full Note bodies, proposal payloads/reasons and general record descriptions stay out of advanced read results. A RAG query can reach the embedding provider. The indexing worker sends eligible Note and document text for embedding when configured. PostgreSQL sessions and locks close before remote provider calls. Backend credentials, owner authorization and the settings map are excluded from model context. Configured credentials are redacted from input echoes and returned hits. Provider requests go to OpenRouter’s API. OpenRouter receives its own provider key for transport authentication. Usage logs contain counts, timings and allowlisted status codes, with no message or tool content.

`OPENROUTER_API_KEY` enables OpenRouter. `OPENROUTER_CHAT_MODEL` defaults to `openrouter/free` and must support tool calling and streaming for those paths. `OPENROUTER_EMBEDDING_MODEL` defaults to `nvidia/nemotron-3.5-embed-1b:free`, adapted to 1,536 dimensions under the existing RAG profile. Choose chat and embedding models separately. Free model availability, rate limits and tool calling behavior can vary. The assistant does not select a paid fallback. Scripted provider tests cover business contracts, and model-generated answers depend on the configured model.

All Compose settings in the following table use the `LIFEOS_AGENT_` prefix and apply to the API. Full environment names are in [the example environment](../../.env.example). The deadline covers setup, tool work and provider time. Retries are bounded by the same chat-call budget and deadline. Only retryable chat failures before an emitted frame are retried. Assistant chat and tool embeddings use the remaining deadline without layering SDK retries. The separate background indexer uses the embedding SDK with a 45-second default per request and up to two SDK retries. Synchronous adapters and database statements observe the deadline cooperatively.

| Suffix | Default |
| --- | --- |
| `CHAT_CALLS` | 6 |
| `TOOL_CALLS` | 12 |
| `TIMEOUT_SECONDS` | 45 seconds |
| `CONTEXT_BYTES` | 65,536 compact UTF-8 bytes over the turn |
| `TOOL_RECORDS` | 50 per bounded result, including composite results |
| `RAG_BYTES` | 6,000 bytes of snippets over the turn |
| `MESSAGE_CHARS` | 8,000 characters |
| `RETRIES` | 1 retry per chat request |
| `CONTEXT_MESSAGES` | 16 messages per chat, stored as complete pairs |
| `CONTEXT_TTL_SECONDS` | 1,800 seconds |
| `CONTEXT_SESSIONS` | 64 chats per process |

## Loopback API example

Use PowerShell 7 against a disposable local installation. Enter its owner token when prompted. The query requires a provider for an answer. With an empty key it returns an error result with code `no_key`. The explicit save and exact replay work without a key.

```powershell
$base = 'http://127.0.0.1:8000'
$owner = Get-Credential -UserName owner -Message 'Local LifeOS owner token'
$http = @{
    Authentication = 'Basic'
    Credential = $owner
    AllowUnencryptedAuthentication = $true
    NoProxy = $true
    Headers = @{ Origin = $base }
    ContentType = 'application/json'
}
$query = @{ message = 'Which tasks are due tomorrow?'; mode = 'query' } | ConvertTo-Json
Invoke-RestMethod @http -Method Post -Uri "$base/api/agent/run" -Body $query

# Submit only after choosing to save this preference.
$command = @{
    request_id = [guid]::NewGuid().ToString()
    actions = @(@{
        operation = 'save_memory'
        data = @{ kind = 'preference'; title = 'Focus hours'; content = 'Prefer mornings for focused work.' }
    })
} | ConvertTo-Json -Depth 6
$receipt = Invoke-RestMethod @http -Method Post -Uri "$base/api/agent/commands" -Body $command
$replay = Invoke-RestMethod @http -Method Post -Uri "$base/api/agent/commands" -Body $command
$receipt
Invoke-RestMethod @http -Uri "$base/api/memory?kind=preference"
```

For a model-generated preview, present its actions and requested targets to the owner before constructing a separate command request with a new UUID. Submit only the actions the owner explicitly selects.
