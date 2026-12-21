# LifeOS Phase 7 verification

Candidate code `ea581866637f519a13cf2bfb72d283c39f6f3229` extends the Phase 6 release `3394307`. All 431 tests passed in 264.489 seconds on a fresh PostgreSQL Compose stand with an empty LLM key. The API image `sha256:a8c9d2d2cf084a2b4d37da5b7b692e90327d453e90a8da13d8f185f8bf2d88e7` uses revision `0020_scheduled_plan_proposals`. Phase 7 keeps adapter state in a separate SQLite volume.

The optional bot image `sha256:97d44cb35b6183c2503ceb175793957d1b4467b340ec7ab2eaeb5ab6b25bcd01` passed 35 mock and adapter tests with Docker networking disabled. Two successive Compose bot containers verified the non-root configuration, default-off delivery, and the delivery preference persisted in the named volume. The additional Whisper build imported the optional dependencies and used real Ogg/Opus decoding to reject synthetic audio over the decoded-duration limit. Russian speech-to-text routing, timeout, cancellation, and cleanup were exercised with a mock transcriber.

Independent review covered sender and private-chat checks, exact proposal versioning, restart-safe update retries, lease-fenced notification delivery, and release integration. Targeted PostgreSQL probes confirmed manual task, timer and export commands with an empty LLM key, distinct proposal validators with exact terminal replay, concurrent notification claims, and lost-delivery recovery.

Live acceptance requires the owner's configured Telegram bot for private polling, messages, file transfer, and notifications. Speech recognition quality requires the local Whisper model and representative audio. See the [Telegram setup guide](phase7.md).
