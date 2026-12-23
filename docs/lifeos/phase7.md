# Telegram bot and voice

The optional bot calls the existing authenticated LifeOS API. It uses long polling and has no public port. Manual commands work with an empty LLM key. The [owner API contract](core.md) and [approval flow](phase4.md) apply to Telegram actions.

## Set up the bot

1. Open the official `@BotFather` chat, run `/newbot`, and save the token in the deployment environment. Leave group invitations disabled for this personal bot. [Telegram bot setup](https://core.telegram.org/bots/features#botfather)
2. With the polling process stopped, send the bot a message in a private chat. Inspect the bot's `getUpdates` response and take `message.from.id` and `message.chat.id` from that message. Use decimal IDs and keep the Bot API request private because its URL contains the token. Use a single poller for the token. If the bot used a webhook before, remove it without dropping pending updates. [Telegram Bot API](https://core.telegram.org/bots/api#getupdates) · [aiogram polling](https://docs.aiogram.dev/en/latest/dispatcher/long_polling.html)
3. Configure `TELEGRAM_BOT_TOKEN`, `TELEGRAM_OWNER_ID`, `TELEGRAM_CHAT_ID`, and the same `LIFEOS_OWNER_TOKEN` used by the API in the deployment env file. Run `docker compose --profile telegram up --build -d telegram` from the intended Compose project. Open the private bot chat and send `/start`.

The bot verifies the numeric sender and private chat on messages and button presses. The named `telegram_state` volume retains bounded update receipts and short-lived button state across restarts. Keep it with the deployment. Confirmation buttons belong to their original bot message, use the reviewed action or proposal version, and expire after ten minutes. Manual plan activation and other sensitive operations use the existing owner decision workflow. An action with an unconfirmed result can be retried up to three attempts across restarts. After that, the bot asks the owner to check current data and continues with subsequent updates.

## Use LifeOS from Telegram

The persistent Russian menu opens **Сегодня**, **Задачи**, **Добавить задачу**, and **Календарь**. **Разделы** contains approvals, timers, analytics, learning, reports and notifications. Use the task list to open, edit or complete a task. The task wizard accepts a title followed by a date and optional time, or **Без срока**. These paths work without a model key.

Speak or type a request naturally. For example, say «Добавь задачу подготовить резюме на вторник к 8 утра» and check the title and exact local deadline on the card. Before approving, «Перенеси её на 10» replaces the deadline and retires the earlier card. Use **Изменить** to correct a task preview or **Отменить** to close it. Model-assisted event requests and other actions remain subject to the existing typed command and approval policy. A clarification is temporary.

Slash commands remain available as shortcuts. Commands accept exact task or report IDs from the corresponding list.

| Action | Command |
| --- | --- |
| Add a task or edit status | `/add <title>` · `/status <id> done` |
| Open a draft or an inbox report | `/plan <id>` · `/report <id>` |
| Browse recent inbox notifications | `/inbox` |
| Start, inspect, or stop the timer | `/timer start <task_id>` · `/timer` · `/timer stop` |
| Read a period or export a file | `/stats week` · `/export activity 2026-12-01 2026-12-07 csv` |
| Ask the assistant | Plain text uses `auto`. `/ai query <text>`, `/ai command <text>`, and `/ai conversation <text>` select an explicit mode. |

Exports follow the [Phase 6 data and date rules](phase6.md#export). The bot sends files from memory and supplies the next page command when available. Model previews display the concrete typed actions before asking for review. A confirmed preview may create a separate proposal for an owner decision. Use an explicit memory action to save information to LifeOS memory.

For proactive delivery, set the timezone in `/api/schedule/settings` and run the [Phase 6 automation worker](phase6.md#run-the-worker). `/schedule` displays the current automation settings. For example, `/schedule morning_time 08:30` sets the morning time and `/schedule enabled on` enables the automation. `/notify on` enables Telegram delivery and `/notify off` pauses new delivery claims. A send already in flight can finish. Delivery uses lease-fenced acknowledgments and can repeat a Telegram message after a lost acknowledgment. The original task, plan, or report remains the same.

## Optional voice input

The text image works with `TELEGRAM_STT_PROVIDER=off`. For local Russian recognition, prepare a multilingual faster-whisper model folder and set `LIFEOS_TELEGRAM_WITH_WHISPER=1` and `TELEGRAM_STT_PROVIDER=whisper`. The [multilingual small model](https://huggingface.co/Systran/faster-whisper-small) preserved more task names, dates and times in the synthetic comparison. The [multilingual base model](https://huggingface.co/Systran/faster-whisper-base) answered faster. Mount the selected folder at `/models/whisper` in an optional Compose override. The container runs as UID `10001`, which needs read access. [Model comparison](phase8-1-verification.md#local-speech-benchmark)

```yaml
services:
  telegram:
    volumes:
      - type: bind
        source: /absolute/path/to/whisper-model
        target: /models/whisper
        read_only: true
```

Run `docker compose -f compose.yaml -f compose.voice.yaml --profile telegram up --build -d telegram`. The provider loads local files on CPU with int8 computation. The process handles one voice message at a time, with a 2 MiB download cap, 90 seconds of decoded audio, a 25-second download deadline, and a 90-second transcription deadline. The temporary audio lives in the bot's `/tmp` memory mount and is removed after processing. Transcripts use the assistant text path. [faster-whisper documentation](https://github.com/SYSTRAN/faster-whisper)
