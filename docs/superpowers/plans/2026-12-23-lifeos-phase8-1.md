# Phase 8.1 implementation plan

> **For agentic workers:** Use `superpowers:subagent-driven-development` for the callback boundary and `superpowers:test-driven-development` for behavior changes.

Make the private Telegram bot usable without typing slash commands. Reuse typed commands, approvals and the owner API. Keep the existing deployment and database outside verification.

| Work | Evidence |
| --- | --- |
| Isolate voice recognition, Telegram routing and model behavior | Same Russian clips for multilingual Whisper variants. Mock the transcript and provider independently. Keep real-owner speech separate. |
| Support short-lived date and task clarification | Frozen owner clock and timezone, one bounded previous request and question, no storage of conversation, expiry and cancellation. |
| Make confirmation revisions safe | Test that edit, cancel and confirm retire sibling buttons atomically, legacy buttons still work, and replay uses the same command receipt. Independently review the callback boundary. |
| Add task cards and menu flows | Exercise date entry, update, completion, pagination, today and calendar, and precise receipts without a provider key. |
| Verify and publish | Run the no-key regression on a fresh named Compose project and the mocked Telegram suite. Review the diff and outgoing commits, then publish to `dev`. Record the remaining owner voice check separately. |
