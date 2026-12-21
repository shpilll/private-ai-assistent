# Automation, analytics, and export

Phase 6 uses PostgreSQL for scheduling, reports, and notifications. The [owner authentication contract](core.md) applies to every endpoint on this page. The [upgrade and recovery runbook](migration-phase6.md) covers existing installations.

## Run the worker

Start the API and set the scheduling timezone in `/api/schedule/settings`. Configure and enable the desired jobs in `/api/automation/settings`, then start the separate process with `docker compose --profile automation up -d automation`. Set `enabled` to `false` to disable new automation effects. Use `docker compose --profile automation stop automation` to stop the process. The worker shares the API image and PostgreSQL database. Run `docker compose --profile automation run --rm --no-deps automation python -m app.automation.worker --once` for a single bounded poll.

- The morning job uses the existing planner to draft today's plan when there is no current draft or active plan. The owner activates a plan through the existing proposal workflow.
- Reminders are derived from current task deadlines, event starts, and learning review dates. A worker rechecks the target and current settings before adding the notification.
- When the active plan has a material conflict, adaptation drafts a correction and creates an approval proposal. The owner decision rechecks its dependencies before activation. A stale proposal can remain visible until it is reviewed or expires.
- Evening reviews capture the current local day. Weekly reviews capture the previous complete Monday–Sunday week. The inbox entry identifies the stored snapshot, available at `GET /api/automation/reports/{id}`. Its `local_date` is the end date of the included period. Use `/api/analytics` for current calculations.

Schedule times are owner-local. On a repeated DST minute the first occurrence applies. A skipped local minute produces no run. Scheduled reports and drafts run within two hours of their due time on the same local date. The worker polls every 15 seconds, discovers up to 200 new eligible occurrences per reminder kind within a 15-minute window, and claims up to 50 jobs per poll. Runs missed before their catch-up window are dropped. Failed jobs retry after one and two minutes while the occurrence remains eligible.

## Settings and inbox

Use `GET /api/automation/settings` to read the current settings and their `ETag`. Send the replacement settings in `PUT /api/automation/settings` with the exact current `If-Match` value. Include the fields you want to retain. Omitted fields take their defaults. The response's `version` is read-only. Missing and stale preconditions return `428` and `412` respectively.

| Field | Default and meaning |
| --- | --- |
| `enabled` | `false`, the global automation switch |
| `morning_time`, `evening_time`, `weekly_time` | `null`, so the corresponding schedule is disabled. Use `HH:MM` in the scheduling timezone. |
| `weekly_weekday` | `0` for Monday through `6` for Sunday |
| `adaptation_enabled` | `false`, the switch for plan-change proposals |
| `deadline_lead_minutes`, `event_lead_minutes`, `review_lead_minutes` | `null` disables that reminder. Use an integer between `0` and `10080` minutes. |
| `date_reminder_time` | `09:00` local time for date-only deadlines and learning reviews |
| `productivity_formula` | `null` disables scoring. See [analytics](#analytics). |

`GET /api/automation/jobs` and `GET /api/notifications` list up to `limit` records (default 50, maximum 200), newest ID first. Use `before_id` for the next page or append `/ID` for a single record. Jobs expose their kind, due time, expiry, processing state, and attempts. Notifications also identify their related entity when applicable. Inbox records remain readable without a transport. The outbox uses a stable idempotency key and fenced leases. Transports must handle possible duplicate sends when delivery succeeds externally and the worker stops before recording the acknowledgment.

## Analytics

`GET /api/analytics?period=day|week|month&date=YYYY-MM-DD` uses the owner-local date as its anchor. When `date` is omitted, the current owner-local date applies. A week starts on Monday and a month follows the calendar. `GET /api/analytics?period=custom&start_date=YYYY-MM-DD&end_date=YYYY-MM-DD` accepts 1–31 inclusive dates. Analytics uses UTC when the owner timezone is unset.

- Task completion counts distinct tasks with recorded completion in the period. Deadline statistics use the exact timestamp when present, or the end of the owner-local due date. Unknown deadline outcomes are reported separately.
- Upcoming deadlines use the seven local dates beginning on the day the report is generated, including when a weekly snapshot summarizes a completed week.
- Plan statistics use the latest approved revision available before each day's cutoff, including superseded revisions for earlier dates. The period totals count a task once. Rest slots do not contribute to the denominator.
- Activity totals use measured or explicitly reported duration. `elapsed_seconds: null` means no duration was established. The report includes daily and grouped aggregates for charting. Learning distinguishes evidence in the period from current topic assessments.
- Goal, project, and attention breakdowns use available links and current metadata. Historical date, title, and relationship edits and deleted records cannot be reconstructed from snapshots that never stored them.

To activate scoring, set `productivity_formula` with `version: 1`, integer weights `plan_completion` and `deadline_adherence` from 0 to 100, and `minimum_sample` from 1 to 100. At least one weight must be positive. The score is the weighted mean of known completion and adherence rates on a 0–100 scale. The response includes observed and successful sample counts. An inactive formula or an enabled metric with too few observations yields `score: null`. Use the assistant's `query` mode when you want an interpretation of the computed facts. Reports and worker jobs run without an LLM key.

## Export

`GET /api/export/{dataset}?format=json&start_date=YYYY-MM-DD&end_date=YYYY-MM-DD` downloads a bounded, transient view. Supported datasets are `tasks`, `calendar`, `plans`, `activity`, `learning`, and `analytics`. Use `json` for structured data, `csv` for a spreadsheet, and `markdown` for a readable document. Specify 1–31 inclusive owner-local dates. The timezone falls back to UTC when unset.

Collection exports accept `limit` (default 50, maximum 200) and `offset` (default 0). Use `X-Next-Offset` when the response includes it. `tasks` also accepts an omitted date range so undated legacy records are reachable. `plans` exports one row per revision item and keeps empty revisions visible in the same pagination. `calendar` includes events and availability. `learning` includes dated study and review evidence. `activity` preserves null duration and the original source and state of each ledger record.

Task date filters match creation, completion, or the effective deadline. Plans and learning use stored local dates. Calendar and timed activity use interval overlap. Activity without an interval uses its stored local date or creation time. Collection JSON includes `dataset`, `timezone`, and `rows`. Analytics returns one report with daily and grouped chart data in JSON and metric/value rows in the tabular formats.

Downloads redact configured credentials and handle saved text as data. Task descriptions, waiting reasons, and event descriptions longer than 4,000 characters are omitted in full and marked with the corresponding `_omitted` field. Responses over 2 MiB return `413`. Reduce the page size or date range and try again. For database backup and recovery, use the [PostgreSQL runbook](migration-phase6.md).
