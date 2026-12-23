# Phase 8.2 Telegram latency verification

## Technical checks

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

## Owner testing pending

The verified images were started locally with a single Telegram poller. The deployment retained the existing database container and Telegram volume. Snapshot checks verified hashes for PostgreSQL and Telegram state before the switch.

Follow the [owner protocol](../superpowers/plans/2026-12-23-lifeos-phase8-2.md#протокол-личного-теста-и-baseline). Record matching title, date and time separately for speech recognition and the proposed action. Collect only counts, durations and match flags. Each clip starts a fresh Whisper subprocess even when the API and bot are warm.

Live timings, owner acceptance and the seven-day pilot remain open. No optimization decision has been made.
