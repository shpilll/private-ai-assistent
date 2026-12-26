# Phase 8.2 Telegram latency verification

The [final verification](#final-verification) covers the current dev build. Earlier sections record how the diagnostics and routing changed during owner testing.

## Initial technical checks

The code baseline is `d2376ff` on dev. Database head remains `0020_scheduled_plan_proposals`. The update keeps the existing model, process lifetime, polling order, command receipts and timeouts.

All 468 tests passed in 249.310 seconds with an empty OpenRouter key on fresh Compose project `lifeos82-verify-final-116`. The PostgreSQL-backed manual Telegram workflow passed again separately. The test project used its own subnet and volume.

The rebuilt Telegram image passed 89 focused tests with networking disabled. Two independent reviews covered the typing task and the complete change. After fixes, the reviewer verified the five findings, including unsupported updates, receipt timing and delivery errors.

A synthetic bot connected to the isolated HTTP API with an empty model key. Text and mock voice received the expected fallback and the next manual task query succeeded. Three messages produced three replies and one typing action. No synthetic content markers or disposable owner token appeared in the captured bot or API logs. No Telegram messages were sent during this check.

One synthetic Russian Ogg/Opus clip ran offline with local Whisper small, two CPUs and 2 GiB in the rebuilt image. The STT subprocess took 11.55 s, including 0.04 s decoding, 5.89 s loading and 4.75 s inference. Temporary audio was removed. This single sample excludes real Telegram delivery and model calls. It cannot establish a live baseline or a performance improvement.

## Reading the diagnostics

- The bot emits one `LIFEOS_LATENCY` JSON row per admitted attempt. It contains fixed labels, numeric timings in milliseconds, counts and missing values. A repeated delivery that reaches the handler is a separate attempt. Unauthorized and already completed updates emit no row.
- `total_ms` runs from receipt of the polling batch until the handler finishes, including reply delivery. `queue_ms` ends at lock acquisition. Telegram transit before polling and after sending requires a separate client stopwatch.
- `decode`, `load` and `infer` are inside `stt`. `llm` and `tool` are inside `api`. An LLM count measures attempts at the model adapter, including a no-key refusal. It cannot establish the number of external HTTP requests. `render` covers instrumented formatting sections. `other_ms` excludes the union of measured top-level intervals. Do not add nested timings or percentiles.
- A zero count means the step was not called. Missing nested metrics are unknown. For observed values report n, median and nearest-rank p95 separately by channel, phrasing, process temperature and outcome. For n below 20 this p95 is the sample maximum.

## First owner session · 23 December 2026

The 11 diagnostic rows from `d2376ff` match the order of the two supplied screenshots. The original outcome code `ok` included two failed date interactions. The table counts those in the observed latency, without treating them as successful commands. Times below are milliseconds from receipt of the polling batch through completion of the handler. A dash means no call.

| Attempt | Observed result | STT | LLM | Tool | Local queue | Total |
|---|---|---:|---:|---:|---:|---:|
| 1 | Start | — | — | — | 0.074 | 375.2 |
| 2 | Task list | — | — | — | 0.070 | 314.1 |
| 3 | Short text preview | — | — | — | 0.290 | 449.3 |
| 4 | Cancel button | — | — | — | 0.075 | 1117.1 |
| 5 | Voice, date rejected | 11282.0 | — | — | 0.134 | 11797.3 |
| 6 | Full text misrouted | — | — | — | 0.060 | 316.0 |
| 7 | Restart conversation | — | — | — | 0.068 | 183.3 |
| 8 | Long text preview | — | 7432.4 | 9.6 | 0.090 | 8052.3 |
| 9 | Voice answer | 9616.7 | 2094.5 | — | 0.057 | 12227.6 |
| 10 | Task list after voice | — | — | — | 0.095 | 192.8 |
| 11 | Voice clarification | 10312.2 | 9094.1 | — | 0.053 | 20025.5 |

| Observed stage or channel | n | Median ms | p95 ms |
|---|---:|---:|---:|
| Text cycle, including manual commands | 7 | 316.0 | 8052.3 |
| Voice cycle | 3 | 12227.6 | 20025.5 |
| Callback cycle | 1 | 1117.1 | 1117.1 |
| Audio download | 3 | 273.3 | 293.0 |
| STT subprocess | 3 | 10312.2 | 11282.0 |
| Audio decode | 3 | 31.4 | 100.7 |
| Model load | 3 | 5237.5 | 5582.3 |
| Inference | 3 | 4483.3 | 5461.0 |
| Model adapter, attempts with calls only | 3 | 7432.4 | 9094.1 |
| Executed tools | 1 | 9.6 | 9.6 |
| Local queue | 11 | 0.074 | 0.290 |
| Formatting | 11 | 0.201 | 0.880 |
| Telegram send time per attempt | 11 | 152.8 | 289.7 |

Each p95 is the maximum of a small sample. Each model-bearing attempt had one model call. Only attempt 8 executed a tool. STT dominated attempt 5 and most of attempt 9. Attempt 11 also spent 9.09 s in the model adapter. The prompt lengths, routing and process temperatures were uncontrolled. No paired speed comparison or general speech accuracy rate follows from this sample.

### Findings and retest

- Both text previews preserved title, date and time. The first voice transcript already contained a dotted single-digit hour with no evening qualifier. No audio was retained. The utterance and any loss of a qualifier during recognition cannot be reconstructed. This path made zero model calls. The old suffix matcher consumed the dotted clock as a calendar date with month zero and left the relative day in the title.
- The failed draft stayed in the deadline step. The next complete request went directly to the date parser. Resetting the conversation removed the pending draft. The same request then reached the model and produced the expected preview.
- The poller awaited attempt 9 before fetching the next batch. Attempt 10 arrived at approximately 21:15:02.495 in the screenshot clock, inferred from the log end time minus 192.8 ms. The outgoing message shows 21:14 with no seconds. Assuming aligned clocks, at least about 2.5 s preceded batch receipt. The exact queue share cannot be recovered. The 0.095 ms local queue starts after receipt. The preceding 12.23 s voice cycle is not a measurement of the task command's wait.
- In `1d0a302`, dotted clocks following a day retain that day. Unqualified ambiguous voice hours prompt for a choice. A time-only reply retains the resolved date. New requests can leave the pending date or model question, while short date and time replies continue it. Repeat the two text paths, an ambiguous voice request followed by an explicit time, an explicit evening request and the voice/task-list pair.
- The new optional `pre_poll_age_ms` measures message age at batch receipt using Telegram's second-resolution timestamp. It includes transport and polling delay, clock skew and up to one second of timestamp rounding. It is an estimate separate from monotonic `queue_ms` and `total_ms`. No source timestamps or message content are added to diagnostics. Polling remains sequential.

## Second owner session · 26 December 2026

The rebuilt `1d0a302` Telegram image passed 97 focused tests offline. A separate disposable Compose project passed 67 Telegram tests with PostgreSQL and a blank model key, including a manual workflow that also passed separately. The suites overlap. The 468-test full run above applies to the original baseline. Independent review identified a short follow-up regression that was reproduced, fixed and rechecked before deployment.

The start command took 281 ms. The single voice attempt took 26.251 s, including 0.321 s download, 13.762 s STT, 11.534 s API time and 0.560 s sending. Within STT, decoding took 0.035 s, model loading 8.528 s and inference 4.321 s. The API recorded one model call (11.271 s) and zero tool executions. Local queue time was 0.078 ms. Message age before polling was unavailable for both updates.

The transcript retained an explicit evening qualifier but used a first-person verb. The local task matcher accepted only imperatives. The assistant fallback returned an error whose exact code was not recorded. No task was applied. In `5ba0d16` the local preview also accepts this recognition variant in a voice request with a title and deadline. It leaves questions marked with a question mark and typed first-person statements on the assistant path. Future assistant failures include an allowlisted code or `unknown`, without the provider message.

## Third owner session · 26 December 2026

The rebuilt `5ba0d16` bot passed 100 focused tests offline. The isolated no-key project passed 70 Telegram tests. Replaying the supplied transcript through a mock voice provider and the real isolated API produced a 19:00 preview with no model call. The task list stayed empty. This verifies routing after recognition. Repeat with a real voice message to check the complete path.

The next live voice attempt retained the evening qualifier but used a plural task noun followed by a comma. The model returned a request for clarification and called no tools. The response was logged as `ok` because the provider returned a free-form answer. The screenshot establishes that the user received a clarification instead of a preview.

The attempt took 27.151 s from polling to completion. The bot spent 0.431 s downloading audio, 10.205 s in STT (0.026 s decoding, 5.414 s loading and 4.286 s inference), 16.298 s in the API (one 16.234 s model call), and 0.164 s sending. Local queue time was 0.144 ms. Pre-poll age was unavailable. This is a single observation.

Code `42162f5` accepts a pause after the task noun in speech. A plural form is eligible for a single preview only with a deadline and a title starting with one apparent infinitive, without common list separators or another apparent infinitive. This is a conservative language heuristic. Typed plural requests, explicit questions and suspected lists stay on the conversational path. The owner must still confirm a preview.

The `42162f5` image passed 102 focused tests. The isolated no-key project passed 72 Telegram checks. Replaying the plural transcript against the isolated API produced a preview for 19:00, zero model calls and no saved task. Separately, a synthetic Russian Ogg/Opus clip passed through local Whisper and the deadline parser with the correct evening time. A live recording remains necessary to verify the owner's speech.

## Fourth owner session · 26 December 2026

The live voice request on `42162f5` produced a confirmation card with the expected task title and local deadline of 27 December at 19:00. The screenshot confirms the preview only. The transcript preserved the word for hours and the evening qualifier.

| Measurement | Elapsed |
|---|---:|
| Bot cycle from polling, n = 1 | 47.911 s |
| Local queue | 0.089 ms |
| Audio download | 0.301 s |
| STT, including 5.525 s model load and 3.704 s inference | 9.756 s |
| API, two calls | 37.547 s |
| Model adapter within API, three calls | 37.460 s |
| Tools within API, three executions | 19.483 ms |
| Telegram send | 0.163 s |

Pre-poll age was unavailable. The adapter accounted for approximately 78% of this observed cycle. The parser recognized the hour and evening qualifier only when adjacent. The intermediate hour unit caused both the local matcher and the manual deadline parser to reject the phrase. The model handled the request successfully. Code `1cf2ac4` accepts Russian hour units followed by an explicit time of day and preserves the distinction between deadlines and durations.

## Live evening deadline retest · 26 December 2026

The `1cf2ac4` bot passed 104 focused tests offline. The isolated no-key project passed 74 Telegram tests. Replaying the latest transcript produced a preview for 19:00 with no model call or task write. A separate synthetic Russian recording passed through local Whisper and the parser with the correct evening deadline.

The owner repeated the voice request and received the correct title and local deadline of 27 December at 19:00. The bot produced a preview without clarification. No creation was confirmed in this attempt.

| Metric | Previous attempt | Retest |
|---|---:|---:|
| Bot cycle | 47.911 s | 16.368 s |
| STT | 9.756 s | 15.729 s |
| Model calls | 3 | 0 |
| Tool executions | 3 | 0 |

The retest took 31.54 s less (65.8%). This is one observation per build with matching recognized wording. STT accounted for 96.1% of the retest, including 8.837 s loading the model and 6.017 s running inference. Audio download took 270 ms, two API calls took 48 ms combined, and sending took 163 ms. Local queue time was 0.102 ms. The separate pre-poll age estimate was 231 ms, subject to Telegram timestamp precision and clock skew. This run did not test a second command queued behind voice.

## Fifth owner session · 26 December 2026

The first voice message on `1cf2ac4` correctly triggered a choice between 07:00 and 19:00 for the next day. The second explicitly requested a new task with a different day and an evening time but omitted its title. The bot treated the whole message as a deadline reply because the command matcher did not recognize the conversational lead-in and required a title. The local parser asked for the date again.

| Voice attempt | Bot cycle | STT | Local queue | Model / tool calls |
|---|---:|---:|---:|---:|
| Correct time clarification | 15.158 s | 14.659 s | 0.132 ms | 0 / 0 |
| Misrouted new task | 18.300 s | 17.270 s | 0.119 ms | 0 / 0 |

Both attempts were classified as clarifications. The screenshot distinguishes the correct question from the incorrect one. Message age before polling was unavailable for the first attempt and estimated at 95 ms for the second.

## Sixth owner session · 26 December 2026

Code `0e8a699` distinguishes a new task command from a deadline-only reply after a conversational lead-in. For a new task with a deadline but no title, it drops the old draft, resolves the requested local date and asks for a title. Supplying the title should produce a confirmation card for that deadline. A date-only reply instead retains the prior title.

The rebuilt bot passed 107 focused tests. The isolated no-key project passed 77 Telegram checks. A replay with a mock transcriber, real API and PostgreSQL returned the time question, then the title question, then a preview for the new title at 19:00. No model calls were made and the task list remained empty before confirmation.

The next three live voice attempts on `0e8a699` yielded the following measurements. Each row represents one clip. Times are milliseconds. No tools ran.

| Result | STT | LLM | Local queue | Total |
|---|---:|---:|---:|---:|
| Ambiguous hour, clarification | 17548.6 | — | 0.091 | 18015.0 |
| Unclear hour after a pause, timeout | 13488.8 | 44946.6 | 0.079 | 59513.5 |
| Split relative date with explicit evening hour, timeout | 14135.3 | 44936.9 | 0.087 | 60072.4 |

Both later transcripts missed the local deadline pattern and reached the model adapter once each. The timeout occurred there. These measurements do not identify the upstream cause.

## Seventh owner session · 26 December 2026

Code `aaca681` accepts pauses and split relative dates in spoken task deadlines. It keeps the new day and requests an exact time when the hour is unintelligible. A clear evening hour with a missing title leads directly to a title question.

The rebuilt bot passed 110 focused tests. The isolated no-key project passed 80 Telegram tests. A replay with a mock transcriber, real API and PostgreSQL produced three clarifications, a preview with the new title at 19:00 and a successful task list response. No model calls occurred.

The following live measurements on `aaca681` are in milliseconds. Each row represents one attempt. No tools ran. The earlier timeout predated this deployment.

| Result | STT | LLM | Pre-poll age estimate | Local queue | Total after polling |
|---|---:|---:|---:|---:|---:|
| Garbled hour, redundant model question | 18338.6 | 6211.7 | — | 0.087 | 25332.6 |
| Evening deadline, title requested | 12675.7 | — | — | 0.153 | 13172.2 |
| Title supplied, correct preview | — | — | 97 | 0.119 | 367.1 |
| Arithmetic question | 15632.2 | 4835.6 | — | 0.124 | 21018.5 |
| Task list after voice | — | — | 18131 | 0.099 | 305.8 |

The poller received the list command about 118 ms after voice handling finished. Its estimated age plus handling time was 18.44 s through completion. Telegram timestamps have second precision and the estimate includes transport and possible clock skew. Sequential polling accounts for the observed order. One sample cannot isolate the exact queue contribution or establish typical latency.

## Eighth owner session · 26 December 2026

Code `70f2107` treats the observed merged word after a spoken relative day as an unclear hour. It asks for a time without inferring a number. The regression test supplies a morning time and checks both the original title and the local deadline in the preview.

The rebuilt bot passed 111 focused tests and the disposable no-key project passed 81 Telegram checks. Replaying both task transcripts with simulated STT and Telegram against the real API and PostgreSQL produced a time question, a new title question, a preview with only the new title and an empty task list. No model calls or task creations occurred.

The following live measurements on `70f2107` are in milliseconds. Each row represents one attempt. Totals start at polling receipt.

| Result | STT | LLM | Tools | Local queue | Total |
|---|---:|---:|---:|---:|---:|
| Ambiguous hour, correct question | 14321.8 | — | — | 0.182 | 14826.5 |
| Explicit evening time, correct preview | — | — | — | 0.129 | 330.1 |
| Cancel | — | — | — | 0.115 | 418.4 |
| Clipped evening marker, two deadline rows | 15959.2 | 26282.7 | 23.9 | 0.072 | 43092.7 |

The last transcript missed the local task grammar. The adapter recorded two model calls and three tool calls. The screenshot matches the preview produced for a date and a timestamp on the same local day. The [core contract](core.md) permits both fields independently. Telemetry contains no action payload, and the screenshot shows a preview only.

## Ninth owner session · 26 December 2026

Code `f9c9aaf` recognizes the observed spoken task verb variant and a clipped evening marker at the end of a task. The local preview binds only the exact timestamp. It preserves the original transcript and leaves general rendering and independent API fields unchanged.

The rebuilt bot passed 112 focused tests and the disposable no-key project passed 82 Telegram checks. With simulated Telegram and STT, real API and PostgreSQL, the first voice request prompted a choice and the text response yielded a 19:00 preview. The second voice request yielded one deadline at 20:00. No model calls occurred and the list remained empty before confirmation.

The verified images were started locally with a single Telegram poller. The deployment retained the existing database container and Telegram volume. Snapshot checks verified hashes for PostgreSQL and Telegram state before the switch.

Both live voice requests produced a single deadline without clarification on `f9c9aaf`. Compared with the test prompts, title, day and time matched semantically in both LifeOS transcripts and both previews. The first preview was cancelled. No confirmation was observed for the second. The first transcript used a split relative day with a complete evening marker, so the exact clipped ending remains covered by automated replay only.

| Attempt | STT ms | Local queue ms | Total after polling ms |
|---|---:|---:|---:|
| Evening preview | 20748.9 | 0.096 | 21650.7 |
| Cancel | — | 0.123 | 398.0 |
| Morning preview | 17158.4 | 0.102 | 18277.9 |

No LLM or tool calls occurred. Pre-poll age and client stopwatch measurements were unavailable. These two samples do not establish typical latency.

## Final verification

On 26 December 2026 the full no-key regression passed **491 tests in 313.322 seconds** with zero skips on fresh Compose project `lifeos82-publish-f213c78`. The real PostgreSQL manual Telegram workflow passed again separately. The deployed bot image passed 112 focused checks offline. These counts overlap. Source `f213c78` has the same backend and Compose configuration as `f9c9aaf`. No additional STT rules, performance tuning or schema changes were made during final verification.

### Controlled measurements

The [protocol](../superpowers/plans/2026-12-23-lifeos-phase8-2.md#протокол-личного-теста-и-baseline) was run on a separate no-key Compose project with real API and PostgreSQL, the same Telegram image as dev, simulated Telegram transport and local Whisper small. The two Russian speech samples were synthesized locally and encoded as Ogg/Opus. Each group reused the same input. Voice used the spoken 24-hour form of 19:00. No owner audio was used.

Each group has one first request after API and bot restart and five repeats without a restart. The four original first readings included a lazy aiogram import in the test harness. They were discarded and measured again after importing aiogram before handling updates, as the real poller does. Repeats were retained. Each voice attempt starts a new Whisper process. Times run from handler receipt to completion with simulated delivery. For five repeats the nearest-rank p95 is the maximum.

| Group and result | First ms | Repeat median ms | Repeat p95 ms | Repeat median local queue ms |
|---|---:|---:|---:|---:|
| Short text, preview | 312.6 | 80.8 | 109.2 | 0.037 |
| Long text, no key | 145.7 | 94.5 | 104.6 | 0.048 |
| Short voice, no key | 14472.7 | 12349.0 | 15060.8 | 0.059 |
| Long voice, no key | 11436.8 | 12125.0 | 14030.3 | 0.073 |

| Voice group | First STT ms | Repeat STT median ms | Repeat STT p95 ms | Repeat load median ms | Repeat inference median ms |
|---|---:|---:|---:|---:|---:|
| Short | 14337.2 | 12223.9 | 14949.3 | 6581.5 | 4986.0 |
| Long | 11303.8 | 12029.3 | 13866.4 | 6245.2 | 5561.9 |

All six short text previews matched the title, local date and time. All twelve voice transcripts contained the expected title, relative day and hour markers. Both synthetic voice inputs and the long text took the assistant route. Each of those 18 attempts stopped at the adapter with `no_key`. No external model requests or tools ran. These times measure error handling. They do not measure successful LLM latency, and no card accuracy can be inferred for those attempts. Each attempt produced one reply. The test task list stayed empty. Voice requests emitted typing actions, and the subsequent manual commands succeeded without typing.

A separate sequential polling check used delayed simulated speech, a configured local time zone and two batches. Both the preview path and the no-key path stopped typing before replying, then served the queued task list once. Captured test logs and diagnostics passed the synthetic marker and disposable token checks.

### Decision and remaining limits

The owner considered the evidence sufficient to identify the main delays. Local recognition dominates the isolated voice measurements. Live sessions also show model waits up to the timeout and delayed receipt of commands during sequential polling. Stop adding individual recognition exceptions. Retain the current settings and polling behavior.

The controlled run excludes real Telegram delivery, individual speech variation and successful external model calls. Earlier owner sessions provide live examples separately. A complete live four-group comparison, client-side typing observation, explicit owner acceptance and the seven-day pilot remain unverified. No subsequent phase has started.
