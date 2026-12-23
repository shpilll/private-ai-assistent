# Phase 8.1 Telegram verification

## Conversational and manual checks

- Text and recognized speech use the same conversational entry point. The owner-local date resolves supported relative deadlines. An ambiguous model request can ask one question and receive one bounded continuation. Conversation state expires after ten minutes and lives in process memory. The existing SQLite store keeps only bounded confirmation actions and update receipts.
- In the isolated stack, a synthesized Russian Telegram-format voice message passed through the real local Whisper provider and produced a task card for 29 December 2026 at 19:00. An exact follow-up changed the deadline to 10:00, the old button was rejected, and repeating the accepted callback left exactly one PostgreSQL task. The voice and text task queries both returned the expected result without an LLM key. Telegram delivery in this check was simulated.
- The no-key PostgreSQL test exercises opening the task wizard from the menu, creating an undated task, reopening it, and completing it by button. Focused tests cover exact event times, clarification without writes, stale or mismatched callbacks, preservation of legacy SQLite buttons, provider failures and replay with the same command request ID.
- A new deployment needs an IANA timezone for its calendar and exact local times. The bot now explains that missing setting.
- All 452 tests passed in 272.184 seconds on the fresh `lifeos-phase81-verify` Docker Compose project with the OpenRouter key blank. All 53 focused Telegram tests also passed with networking disabled. The PostgreSQL-backed task wizard test passed separately with the model key blank.

## Local speech benchmark

Sixteen synthetic Telegram-format Russian clips used eight phrases spoken by each of two local Windows SAPI voices. They covered titles, calendar requests, relative and absolute dates, times and short revisions. Each Systran multilingual model processed the same Ogg/Opus files offline in shuffled order. Measurements include a cold subprocess per clip, CPU int8 inference with two threads, beam size one, Russian recognition and VAD. The test container had two CPUs and 2 GiB of memory.

| Model | All key details preserved | Raw normalized word error rate | Median / p95 | Peak memory |
| --- | ---: | ---: | ---: | ---: |
| tiny | 2/16 | 44.8% | 2.91 / 9.73 s | 274 MiB |
| base | 8/16 | 27.1% | 4.93 / 8.82 s | 360 MiB |
| small | 14/16 | 18.8% | 12.18 / 17.55 s | 753 MiB |

The key-detail score accepts equivalent numeric forms. Raw word error counts digit and word differences. Use `small` for the owner pilot if this latency and memory use fit. `base` is the faster option. `small` still misspelled the task title in both résumé examples.

An independent baseline probe supplied an exact transcript and reproduced loss of the next message's context in the text route. A simulated provider failure also returned no write. The Phase 8 live report lacks the transcripts needed to attribute its two clarifications to STT, routing or the language model.

## Owner acceptance pending

Verify several natural Russian voice requests with the owner before starting the seven-day pilot. Cover titles, dates, times, a correction and a calendar event. Record how often correction is needed and the end-to-end response time. Live Telegram delivery and model behavior for Phase 8.1 are still pending. [Telegram setup](phase7.md)
