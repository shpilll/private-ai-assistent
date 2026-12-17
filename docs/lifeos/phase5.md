# Phase 5 · Activity and learning tracker

Use the owner API to record actual work, run a timer, or append explicit learning evidence. These routes work with an empty OpenRouter key. Task deadlines and estimates remain planning inputs. Ordinary chat, task completion, retrieved text and tool output never change learning assessment.

## Owner access and versions

Send `Authorization: Bearer <owner-token>`, or use HTTP Basic with username `owner` and the owner token as password. Basic writes require a matching `Origin` (or same-origin `Referer`). All tracker routes require owner authentication. The server supplies authority for writes.

For addressed edits, cancels, archives, task completion with activity, evidence, and review-task links, first GET the resource and send its exact quoted strong `ETag` as a single `If-Match` header. Missing tags return 428, and stale, weak, wildcard or combined tags return 412. Read a fresh version and review the current record before retrying. Timer stop is addressed by ID and has its own replay behavior. Resource tags are opaque. Read individual records for tags rather than using list results or constructing headers from numeric versions.

## Activity and timers

| Route under `/api` | Request and result |
| --- | --- |
| `GET /activities` | Recorded rows, newest IDs first. Optional `task_id`, `category_id`, `offset`, `limit`. |
| `POST /activities` | Manual activity. Returns 201, record and activity ETag. |
| `GET /activities/{id}` | Record and activity ETag. |
| `PATCH /activities/{id}` | Correct a recorded activity with its tag. Returns record and new tag. |
| `DELETE /activities/{id}` | Cancel an activity with its tag. A running timer can also be cancelled through its timer route. Returns 204. |
| `GET /activity-timer` | Running record and tag, or JSON `null`. |
| `POST /activity-timer` | `{"task_id":41}` with optional `learning_topic_id`. Returns 201, running record and tag. |
| `POST /activity-timer/{id}/stop` | No body. Returns the recorded timer and its tag. Repeating stop on the recorded timer returns the existing record. |
| `DELETE /activity-timer/{id}` | Cancel a running timer with its tag. Returns 204. |
| `POST /tasks/{id}/complete-with-activity` | Task tag and optional activity data. Returns `{"task":…,"activity":…}` and the new **task** tag. |

Activity records include ID, links, supplied or recorded times, reported date and its day bounds, duration, outcome, comment, source (`manual` or `timer`), state (`recorded`, `running`, or `cancelled`), creation and update timestamps, and version. A manual create requires exactly one timing shape. Corrections can replace timing as a pair or omit both pairs to keep timing. Optional `task_id`, `category_id`, `learning_topic_id`, `outcome` (2,000 characters) and `comment` (4,000 characters) may be cleared with explicit null where link rules permit. The category must agree with the linked task's resolved area and learning roadmap area.

```json
{"task_id":41,"started_at":"2026-12-01T10:00:00+07:00","ended_at":"2026-12-01T11:30:00+07:00","outcome":"Practiced SQL joins"}
```

```json
{"local_date":"2026-12-01","duration_seconds":5400,"learning_topic_id":17}
```

Exact timestamps require offsets and whole seconds. They are stored as instants in UTC, with positive elapsed seconds and half-open intervals. Both timing shapes cap duration at 2,147,483,647 seconds. A report specifies a calendar date and positive integer seconds. Its time-of-day fields are null. The owner's scheduled zone (UTC until configured) supplies the frozen day bounds for overlap checks. Reports stay on their explicit date after zone changes. Summaries split exact intervals using the current zone, including shorter or longer DST days. Task and review due dates are separate calendar dates.

Exact intervals cannot overlap one another, including a running timer. A reported day conflicts with an intersecting exact interval or a report with the same date and duration only when both records share a task ID, or when both are taskless and share a category ID, including null. Conflict returns 409. Adjacent exact intervals may share a boundary. One owner timer may run at a time, persists across API restart, and needs at least one elapsed second before stop. After a lost start response, read the active timer before starting again. Cancellation preserves a history row and removes it from recorded totals.

Stop a running timer before deleting its task. Deletion clears the timer's task link and leaves it running. If the taskless timer now shares a category with an overlapping taskless report, stopping it can return 409. Read the timer's current ETag to cancel it.

Complete-with-activity atomically marks the task done and optionally saves a row. Omit the body or use `{}` for completion without activity. Use `{"outcome":"Practiced SQL joins"}` or a nonempty `comment` for explicitly unknown duration. Timing and local date remain null for that row, which is counted on its creation day in the current owner zone. Use a timing pair for a measured record. A failed activity validation leaves the task unchanged. A completed task cannot be completed again through this route. Ordinary task completion retains its existing behavior.

`GET /api/activities/summary?start_date=2026-12-01&end_date=2026-12-07` accepts 1–31 inclusive local dates and optional `task_id`, `category_id`, `topic_id`. It returns zone, date range, elapsed seconds, distinct record count, unknown-duration count, completed task count, ordered daily totals and category/task/topic groups. Null elapsed seconds means there was no known duration in that result. Group IDs may be null for unlinked rows. Each group returns up to 50 items plus `total_groups`. A task's estimate and due date contribute no actual seconds.

## Learning records and review

All routes below are under `/api/learning`. Lists use `offset` (default 0) and `limit` (default 50, maximum 200), as does the activity list.

| Route | Request and result |
| --- | --- |
| `GET/POST /roadmaps` | List unarchived roadmaps or create one with `title`, `category_id`, `learning_goal`, optional `description` and `status` (draft default or active). Create returns 201 and tag. |
| `GET/PATCH/DELETE /roadmaps/{id}` | Read, edit those fields, or archive. Patch returns a new tag and DELETE returns 204. Archived roadmaps remain readable by ID. |
| `GET/POST /topics` | List unarchived topics, optionally filtered by `roadmap_id`, or create one with `title`, `roadmap_id`, optional `description`, `parent_id`, `position`, `next_review_on` and link arrays. Create returns 201 and tag. |
| `GET/PATCH/DELETE /topics/{id}` | Read, edit topic fields including `archived`, or archive. Patch returns a new tag and DELETE returns 204. Archived topics remain readable by ID. |
| `GET /records` | Append-only evidence history. Filter by `topic_id` and `kind` (study or review). |
| `POST /topics/{id}/records` | Send evidence with the topic tag. Returns 201 with the record and **resulting topic** tag. |
| `POST /topics/{id}/review-task` | Send `{"task_id":41}` or `{"title":"Repeat SQL joins","due_date":"2026-12-03"}` with the topic tag. Returns 201 and updated topic with its tag. |
| `GET /reviews` | Active-roadmap unarchived review topics. Use `as_of` (owner-local today by default) and `overdue_only=true` to select dated items strictly before that day. With the default filter, due items include dates on or before that day and unscheduled topics marked `needs_review`; the latter retain a null date. |
| `GET /progress` | `total_topics` and `status_counts`, optionally filtered by `roadmap_id` and `topic_id`. Includes drafts, excludes archived topics and roadmaps. |

Roadmap and topic records include `id`, `title`, `description`, `version`, `created_at`, and `updated_at` alongside their domain fields. Topic views expose `status`, `archived`, `last_studied_on`, `next_review_on` and `review_task_id`. Evidence rows include `id`, `topic_id`, `previous_status`, `status`, `next_review_on`, `review_task_id`, and `created_at` alongside the submitted evidence and links.

Topic links use `linked_task_ids`, `linked_note_ids`, and `linked_document_ids`, up to 50 IDs per list. Topics can form a same-roadmap hierarchy without cycles. Archive dependent active topics before their parent or roadmap. A topic begins at `not_started`. Supply `status` in a learning record to explicitly assess it as `not_started`, `in_progress`, `mastered`, or `needs_review`. Omit `status` for a factual record preserving the assessment. Explicit null is invalid. Both previous and resulting status are saved. Optional evidence fields are `result`, `gaps`, `comment`, `review_instructions`, the three link arrays, `next_review_on`, and `review_task`. Omit `next_review_on` to retain the current date or send null to clear it. Evidence may be recorded on an unarchived draft roadmap.

```json
{"kind":"study","local_date":"2026-12-01","result":"Practiced SQL joins"}
```

```json
{"kind":"review","local_date":"2026-12-01","status":"needs_review","gaps":"Outer joins","next_review_on":"2026-12-03","review_task":{"title":"Repeat SQL joins","due_date":"2026-12-03"}}
```

A review task requires an active roadmap and area, and an unarchived topic. An existing task must be open and eligible for the roadmap area. An existing open review task prevents a second active link. A completed or cancelled review task can be succeeded by a new review task. Its completion alone changes no assessment and creates no evidence. A review date alone creates no task, reminder or scheduled job. Deleting a linked task, note or document preserves the ledger and evidence. Topic and evidence link arrays retain historical IDs, so deleting a referenced record can leave the topic ETag unchanged. Live foreign keys such as `activity.task_id` and `topic.review_task_id` become null when their target is deleted.

## Structured commands and model tools

`POST /api/agent/commands` accepts a UUID `request_id` and 1–8 ordered `actions`. The [Phase 4 contract](phase4.md) defines authorization, previews, batch bounds, replay and proposals. Each Phase 5 action uses its direct HTTP DTO under `data`. Addressed actions use `target_id` and `if_match`; `stop_timer` takes only `target_id`. Cancels and archives omit `data`. Completion may omit `data`.

| Domain | Operations |
| --- | --- |
| Activity | `create_activity`, `update_activity`, `cancel_activity`, `start_timer`, `stop_timer`, `cancel_timer`, `complete_task_with_activity` |
| Learning | `create_learning_roadmap`, `update_learning_roadmap`, `archive_learning_roadmap`, `create_learning_topic`, `update_learning_topic`, `archive_learning_topic`, `record_learning`, `create_review_task` |

```json
{"request_id":"b7cffd00-8cdf-4fb9-86a6-871b546d37ee","actions":[{"operation":"create_activity","data":{"local_date":"2026-12-01","duration_seconds":5400}}]}
```

Retry the identical envelope to replay its receipt, including after restart. A changed action under the same UUID returns 409. Field omission is significant for tracker actions. Older Phase 4 receipts retain their original request normalization and results. Tracker results identify the primary object by type, ID and ETag, with a version for mutable rows. Completion identifies Task and can include related Activity. Evidence identifies LearningRecord and includes the resulting LearningTopic and optional Task. Standalone review identifies LearningTopic and includes Task. Failed actions roll back the entire batch. Use a fresh UUID for a new intent. Direct CRUD has its own version and overlap checks. Use structured receipts when generic retry after a lost response matters.

In opt-in `query`, `auto`, and `command` modes, the added read allowlist is:

| Tool | Inputs |
| --- | --- |
| `get_active_timer` | Empty object. |
| `get_activities` | `id` alone, or page with optional `task_id`, `category_id`. |
| `get_recorded_time` | `start_date`, `end_date`, optional `task_id`, `category_id`, `topic_id`, `limit`. |
| `get_learning_roadmaps` | `id` alone or page. |
| `get_learning_topics` | `id` alone, or page with optional `roadmap_id`. |
| `get_learning_records` | Page with optional `topic_id`, `kind`. |
| `get_learning_reviews` | Page with optional `as_of`, `overdue_only`. |

Tool pages use strict integer `offset` 0–10,000 and `limit` 1–50, defaulting to 0 and 12. Turn budgets can reduce projections further. Recorded-time shares its item budget across days, then category, task and topic groups, and retains whole-period totals and a truncation flag. Tagged read projections support typed previews. Evidence projections may contain up to 240 UTF-8 bytes each of result and gaps after redaction. Comments, instructions, links and imported transcript bodies are excluded. Tracker text is persisted only through explicit owner writes and is outside the knowledge index, command receipts and audit payloads. Provider-bound tool results pass through the existing credential redactor and context-byte cap.

`prepare_command` validates each action's typed data and versions against the same snapshot. The owner submits the selected actions to the command endpoint, where they run in order in one transaction. Actions that conflict with each other can pass preview and still fail at execution, rolling back the whole batch. Existing reviewed actions and task/plan proposals still use their established approval routes. Conversation and legacy assistant modes keep their existing tool behavior. See the [upgrade and rollback runbook](migration-phase5.md) before launching against a Phase 4 database.
