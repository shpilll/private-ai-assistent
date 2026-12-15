# LifeOS Phase 3 scheduling and daily planning

The owner records commitments and availability, generates a ranked draft for a local date, edits its task list and decides whether to activate it. The API works without a model key. Existing installations use the [Phase 3 upgrade runbook](migration-phase3.md).

## Authentication and version checks

Use the owner bearer credential or Basic authentication as `owner`. Basic-authenticated writes require the same origin. The application issues the owner execution context. Request bodies contain business inputs only. The existing [Phase 2 policies](phase2.md#identity-grants-and-area-policy) still govern scoped task commands.

Single-record calendar reads and writes that return a record, and full plan views, return a strong `ETag`. Send its complete quoted value as `If-Match` on versioned mutations. A missing required validator returns 428. An incorrect, weak or multiple validator returns 412. Read the current resource before retrying. Anonymous requests return 401 and cross-origin Basic writes return 403.

## Settings, events and availability

| Method and path | Request and result |
| --- | --- |
| `GET /api/schedule/settings` | Read `timezone`, `daily_limit_minutes`, `reserve_minutes` and `version`. A new profile starts with three null settings and version 1. |
| `PATCH /api/schedule/settings` | Partial update with `If-Match`. Select an IANA zone, a positive integer workload limit or a nonnegative integer reserve in minutes. Null clears that setting. |
| `GET /api/schedule` | Read one calendar view per local date. Each contains `local_date`, `timezone`, UTC `window`, `free`, `unknown`, intersecting scheduled `events`, `availability`, `diagnostics` and `settings`. |
| `GET /api/events` | List intersecting events, including cancelled records. |
| `POST /api/events` | Create with `title`, `start_at` and optional `description`, `category_id`, `end_at`, `status`. Returns 201. Status defaults to `scheduled` and the other state is `cancelled`. The server sets `id`, `source` to `owner_direct` and `version`. |
| `GET /api/events/{id}` | Read one event. |
| `PATCH /api/events/{id}` | Partial event update with `If-Match`. Null clears an optional link or end. |
| `DELETE /api/events/{id}` | Cancel with `If-Match`. Returns 204. The cancelled record remains readable. |
| `GET /api/availability` | List intersecting availability records. |
| `POST /api/availability` | Submit `{"entries":[...]}` with 1–200 entries. Each specifies `state` (`free`, `busy` or `unknown`) and either `local_date` or both `start_at` and `end_at`. Returns 201 with records in request order. Each record includes `id`, the absolute endpoints, `local_date`, `timezone` and `version`. Timed entries have null date and zone. |
| `GET /api/availability/{id}` | Read one entry. |
| `PATCH /api/availability/{id}` | Partial update with `If-Match`. A state-only update retains geometry. `local_date` sets full-day geometry in the current zone. Replacing a full-day entry with timed geometry requires both timestamps. |
| `DELETE /api/availability/{id}` | Delete with `If-Match`. Returns 204. |

The schedule, events and availability lists require inclusive `start_date` and `end_date` query parameters spanning 1–31 dates. Dates use `YYYY-MM-DD`. Timestamps use RFC3339 with seconds and a known offset, for example `2035-01-03T08:30:00+01:00` or `2035-01-03T07:30:00Z`. The API rejects naive and numeric timestamps and the unknown offset `-00:00`. It normalizes absolute instants to UTC. Intervals include their start and exclude their end.

When the zone is unset, schedule, event and availability range reads return 409 with `timezone_required`. The same applies to writes that set full-day availability geometry and to generating or replacing a draft. Timed event and availability writes can occur before zone selection. A local day resolves its start and following local boundary separately. Daylight saving can produce 23- or 25-hour days. For a skipped midnight the day starts at its first valid instant. A continuous date with a repeated midnight starts at its first occurrence. A skipped or disjoint historical date returns 422 with `nonexistent_local_day` or `disjoint_local_day`. When expressing a repeated wall time, use an explicit offset to choose its occurrence. Changing the owner's zone changes future date calculations. Existing timed records and full-day availability retain their stored instants, and a full-day entry keeps its original date and zone unless the owner edits its geometry.

A scheduled event with an end occupies time wherever it intersects a day, including across midnight. Overlapping fixed events are kept and produce `overlapping_events` diagnostics. An event with a null end preserves that null and makes the rest of its start day uncertain, with an `open_ended_event` diagnostic. Explicit busy intervals and fixed events take precedence. Explicit unknown and gaps remain uncertain. Only explicit free time that survives those rules provides capacity. Overlapping entries of the same availability state coalesce in the calendar view. Contradictory availability writes return 409 with `availability_conflict` and leave the batch unchanged.

## Plans and approvals

| Method and path | Request and result |
| --- | --- |
| `POST /api/plans/{local_date}/draft` | Generate a ranked draft with an empty body or `{}`. Returns 201 with the revision and its ETag. |
| `GET /api/plans/{local_date}` | Read the active revision and ETag, or 404. |
| `GET /api/plans/{local_date}/revisions` | List revision summaries, newest first. An unused date returns an empty list. |
| `GET /api/plans/{local_date}/revisions/{revision}` | Read the full revision and ETag. |
| `PATCH /api/plans/{local_date}/revisions/{revision}` | Replace a draft's complete ordered `items` array with `If-Match`. Returns the saved draft and ETag. |
| `POST /api/plans/{local_date}/revisions/{revision}/proposal` | Seal the reviewed draft with `If-Match` and a nonblank `reason` of up to 500 characters. Returns 201 with a pending proposal. |
| `GET /api/plans/{local_date}/conflicts` | Read diagnostics for the active revision against current inputs, or 404. |
| `POST /api/plans/{local_date}/adaptation` | Propose a replacement for the active revision. Supply the same `reason` and optional `items`. Omit `items` or send null to generate a ranked draft. Send an empty array for an explicit empty task list. Returns 201 with a pending proposal or 404 without an active plan. |
| `POST /api/plans/{local_date}/revisions/{revision}/close` | Close the active revision with its reviewed `If-Match` and an empty body or `{}`. Returns the closed revision and a new ETag. |
| `GET /api/proposals`, `GET /api/proposals/{id}` | Read Phase 2 task proposals and Phase 3 plan proposals. |
| `POST /api/proposals/{id}/approve`, `POST /api/proposals/{id}/reject` | Use the existing owner decision routes with an omitted body, JSON null or `{}`. A successful decision or an identical terminal retry returns 200. Conflicting, expired or opposite decisions return 409 with the saved proposal representation. |

A replacement item contains an existing `task_id` and optional `scheduled_start` and `scheduled_end`. To place it in time, supply both endpoints in order and within one known-free interval. To keep it untimed, omit both or set both to null. The array order is the task order. Remove an item by omitting it from the array. This leaves its task and external deadline intact. Fixed events come from the calendar. For an eligible task, a missing endpoint on a timed item or a pair with the end at or before the start returns 409 with `invalid_plan_items` and the `invalid_slot` diagnostic. Duplicate tasks, overlapping slots, slots in the past or outside known free time, invalid task states and workload overflow also return 409 with diagnostics and discard the replacement. Schema violations such as a malformed timestamp return 422, as does a reference to a nonexistent task.

The revision sequence is per local date. A `draft` is editable and may include warnings or untimed work. Approval makes it `active` and atomically marks the previous active revision `superseded`. The owner may close the active revision to make it `closed`. Past revisions and closed plans retain their reviewed contents. The owner can read the active plan, list or read saved revisions and close the active plan after clearing the zone. While the zone is unset, requesting conflicts for an active plan returns 200 with a `calendar_unavailable` diagnostic. A full plan includes revision metadata, creation and approval times, the planning reference, captured calendar and tasks, capacity metrics, placement and ranking explanations and diagnostics. `current_task_statuses` separately exposes current status or a missing marker for each referenced task. Passage of time has no task state effect.

A plan proposal is `operation: "plan_activate"`, with `origin: "owner_http"`, a null `area_id` and the target plan ID in `target_id`. Its `payload` includes the referenced plan ID, local date, revision, ETag, dependency digest and active baseline. Fetch that revision to review the captured plan. The approved result is `{"plan_id": ...}`. Older task decisions still return `{"task_id": ...}`. The server binds the review to the stored proposal and gives it ten minutes to be decided.

Approval rechecks the draft and the active baseline, settings, overlapping events and availability, task versions and linked project, goal and area dependencies, and applicable completion facts. Automatic drafts include the current candidate set. Manual drafts use the selected tasks and relevant completion facts. A changed input can make a proposal conflict, including an insertion that changes calendar membership. Proposal creation can return 409 with codes such as `plan_inputs_changed` or `active_plan_changed`. Review new inputs and create a fresh proposal when approval returns `conflict`.

The server checks the live UTC clock under the transaction lock at sealing and approval. A timed slot has elapsed when its end is at or before that clock. Any elapsed slot blocks a new seal with 409, code `plan_slots_elapsed`, and one `slot_elapsed` diagnostic per elapsed slot. An approval before the proposal expires records a terminal `conflict` with no result when a slot has elapsed. Proposal expiry takes precedence over elapsed slots. Untimed items and slots that have started and are still running pass this check. Clock passage alone leaves the dependency digest and saved revisions intact. Historical reads remain available and terminal decision retries return the saved outcome.

An adaptation creates a draft and proposal together. Rejection leaves the active plan and saved draft intact. The conflict read can report changed dependencies, a missing or changed task, a slot no longer known free, or live calendar diagnostics such as `overlapping_events` and `open_ended_event`. Two overlapping bookings are reported even when their records have remained unchanged since approval. The read leaves the active revision intact. An L2 task grant cannot activate or change a plan.

### Example using PowerShell 7

Run on a disposable instance with a fresh calendar. Set `$base` to its published loopback URL and enter its owner password when prompted. Use a future date and matching timestamps if you run this after the illustrated date.

```powershell
$base = 'http://127.0.0.1:8000'
$owner = Get-Credential -UserName owner -Message 'LifeOS owner password'
$http = @{
    Authentication = 'Basic'
    Credential = $owner
    AllowUnencryptedAuthentication = $true
    NoProxy = $true
    ContentType = 'application/json'
}
$origin = @{ Origin = $base }
$day = '2035-01-03'
$planUrl = "$base/api/plans/$day"

Invoke-RestMethod @http -Uri "$base/api/schedule/settings" -ResponseHeadersVariable settingsHeaders
$versioned = $origin + @{ 'If-Match' = $settingsHeaders.ETag[0] }
Invoke-RestMethod @http -Method Patch -Uri "$base/api/schedule/settings" -Headers $versioned `
    -Body '{"timezone":"Europe/Berlin","daily_limit_minutes":240,"reserve_minutes":30}'
Invoke-RestMethod @http -Method Post -Uri "$base/api/availability" -Headers $origin `
    -Body '{"entries":[{"state":"free","start_at":"2035-01-03T09:00:00+01:00","end_at":"2035-01-03T12:00:00+01:00"},{"state":"unknown","local_date":"2035-01-04"}]}'
Invoke-RestMethod @http -Method Post -Uri "$base/api/events" -Headers $origin `
    -Body '{"title":"Planning meeting","start_at":"2035-01-03T09:30:00+01:00","end_at":"2035-01-03T10:00:00+01:00"}'
Invoke-RestMethod @http -Uri "$base/api/schedule?start_date=$day&end_date=$day"

$task = Invoke-RestMethod @http -Method Post -Uri "$base/api/tasks" -Headers $origin `
    -Body '{"title":"Revise project notes","priority":"high","estimated_minutes":45,"due_date":"2035-01-03"}'
$draft = Invoke-RestMethod @http -Method Post -Uri "$planUrl/draft" -Headers $origin -Body '{}' `
    -ResponseHeadersVariable draftHeaders
$revisionUrl = "$planUrl/revisions/$($draft.revision)"
$items = @{ items = @(@{
    task_id = $task.id
    scheduled_start = '2035-01-03T10:00:00+01:00'
    scheduled_end = '2035-01-03T10:45:00+01:00'
}) } | ConvertTo-Json -Depth 4
Invoke-RestMethod @http -Method Patch -Uri $revisionUrl -Body $items `
    -Headers ($origin + @{ 'If-Match' = $draftHeaders.ETag[0] }) -ResponseHeadersVariable editedHeaders
$proposal = Invoke-RestMethod @http -Method Post -Uri "$revisionUrl/proposal" `
    -Headers ($origin + @{ 'If-Match' = $editedHeaders.ETag[0] }) -Body '{"reason":"Review the selected work"}'
Invoke-RestMethod @http -Uri "$base/api/proposals/$($proposal.id)"
Invoke-RestMethod @http -Uri $revisionUrl
# After reviewing the revision
Invoke-RestMethod @http -Method Post -Uri "$base/api/proposals/$($proposal.id)/approve" -Headers $origin

Invoke-RestMethod @http -Uri $planUrl
Invoke-RestMethod @http -Uri "$planUrl/conflicts"
$adaptation = Invoke-RestMethod @http -Method Post -Uri "$planUrl/adaptation" -Headers $origin `
    -Body '{"reason":"Consider deferring the planned work","items":[]}'
Invoke-RestMethod @http -Uri "$planUrl/revisions/$($adaptation.payload.revision)"
# After reviewing the replacement
Invoke-RestMethod @http -Method Post -Uri "$base/api/proposals/$($adaptation.id)/reject" -Headers $origin
```

## Ranking and capacity

Ranking is a deterministic Python computation over validated inputs. It returns each score component, the deadline state, fit and an urgent flag. The default score is

```text
3 × task_priority + 2 × (area_priority − 3) + 6 × deadline_urgency
+ min(overdue_days, 7) + 2 × fits + stalled_weeks
```

Task priority maps `low`, `normal`, `high`, `critical` to 1–4. Area priority uses the saved strategic value, with 3 as the neutral fallback. The seeded values are 5 for job search and university, 4 for Python Core and AI Engineering, 3 for own projects, and 2 for master's study and personal life. Owner changes carry forward. Deadline urgency is 4 for overdue, 3 for due today, 1 for the next three local days and 0 for later or absent deadlines. Estimated work earns `fits = 1` when it can fit one contiguous slot within the available budget before other tasks are placed. `stalled_weeks` counts whole weeks since the last known area completion, capped at four. Unknown completion history earns zero points. The weight values are technical defaults configurable by Python callers via `RankingWeights`. The HTTP settings cover the planning zone, workload limit and reserve.

The planning reference is the later of the supplied clock and the start of the requested day. Exact deadlines use UTC instants to detect overdue work and the reference zone for day labels. For a missed instant, overdue days are one plus the whole elapsed days since the deadline. Date-only deadlines compare local calendar dates, and their overdue days count the intervening date difference. Ties sort by deadline kind (exact, date-only, then absent), ascending within that kind, then ascending task ID. A change in urgency can outrank a higher area priority. Ranking leaves stored priority and permissions intact.

Automatic placement takes `todo`, `in_progress` and `deferred` tasks with a known release time at or before the planning reference. It excludes inbox, waiting, done and cancelled tasks, and deferred tasks without an effective release. The owner can explicitly carry otherwise ineligible nonterminal tasks as untimed items for review. The planner uses no guessed duration. Automatic placement keeps unknown estimates untimed and warns. An explicit timed item can carry a slot supplied by the owner even when the estimate is unknown.

The engine counts elapsed known free time remaining at the reference. Known fixed-event time is the union of occupied time in the day. The task budget is the lower of known free time minus reserve and, when configured, the daily limit minus fixed time, with a floor of zero. If reserve is unset, the engine uses a technical default of 30 minutes. Setting it to 0 is an explicit choice. Ranked tasks take the earliest contiguous slot that fits the remaining budget. This greedy placement does not split tasks or optimize the whole day. Unplaced or late work and unknown availability remain visible. `fixed_workload_exceeded` flags fixed commitments beyond the limit.

A manual slot can be shorter than the task's known estimate. The budget counts the actual elapsed slot length. `slot_estimate_shortfall` reports `task_id`, `estimated_minutes`, `scheduled_minutes` and `shortfall_minutes`. An unknown estimate stays null and produces `unknown_task_duration`. For eligible critical, overdue and due-today tasks, `urgent_overload` flags a missing slot, an estimate shortfall or a slot after a deadline that was still open at the planning reference. `slot_after_deadline` flags a slot that ends after its deadline, including for overdue work. The owner can approve a warning-bearing draft if the approval checks pass.

## Architecture and transaction boundaries

FastAPI routes pass the trusted owner context to the scheduling, planning and approval services. The calendar service projects PostgreSQL records into one UTC interval view per local day. The ranking and placement modules consume typed snapshots and return pure results. The planning service saves each revision with typed JSONB content and its captured dependencies. PostgreSQL enforces a unique revision number per date and a partial unique index for the active revision.

Calendar and plan writes share the core transaction lock with task and policy writes. The Phase 2 approval service seals the reviewed snapshot and owns promotion. Approval, superseding the old active revision, the proposal result and a payload-free activation audit commit in one transaction. A database error rolls them back together. The same saved decision can be replayed without another activation or audit. Closing a plan records its audit in the same transaction. Scheduling and planning run when requested through the API.
