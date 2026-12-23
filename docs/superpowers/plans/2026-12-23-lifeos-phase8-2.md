# LifeOS 8.2 — Диагностика задержек и обратная связь Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Измерить, где владелец ждёт ответ Zen на текст и голос, проверить точность и показывать обработку долгих запросов без дополнительных сообщений.

**Architecture:** Один замер на попытку обработки обновления Telegram. Бот собирает локальные интервалы, получает вложенные длительности из приватного канала Whisper и заголовка ответа API и пишет одну обезличенную строку. Единственное видимое изменение — временный статус «печатает».

**Tech Stack:** Python >=3.12, unittest, asyncio, aiogram, httpx, FastAPI, локальный faster-whisper, PostgreSQL, Docker Compose, PowerShell 7.

**Spec:** Приложение `2026-12-23-lifeos-v1.1-polish (1).md`, разделы «Общие ограничения», «Этап 8.2», «Обязательный UX-гейт владельца». [Состояние](../../../PROJECT_STATE.md) · [Контракт 8.1](../../lifeos/phase8-1-verification.md) · [Telegram](../../lifeos/phase7.md) · [Запуск](../../lifeos/local-operations.md).

## Global Constraints

- Исходный AI-ass, dev, старт 8ab4598. Без worktree, новых сервисов, миграций, VPS, платных моделей и изменений master.
- Один владелец, только его приватный чат. Сохранить L0/L1/L2, явное сохранение памяти, версии, подтверждения, идемпотентность и ручные команды без LLM.
- Никаких пользовательских текстов, файлов, транскрипций, аргументов инструментов, URL, идентификаторов, токенов или произвольных ошибок в диагностике. Никаких личных настроек в Git. Тесты изолированы от рабочей БД и env.
- Сохранить 90 с / 2 МиБ, временные файлы, таймауты, последовательный polling, кнопки и уточнения 8.1. Оптимизация только в 8.5. Оформление, лицензия и настройки вне этапа.
- После согласования плана использовать executing-plans для обычных задач. Для изменения конкурентного поведения в задаче 4 применить subagent-driven-development с отдельным исполнителем и независимыми проверками требований и кода по [AGENTS.md](../../../AGENTS.md). При изменении границ авторизации или повторов остановить расширение объёма и пересмотреть риск.

## Review Focus

1. Второй update в одном пакете ждёт первый, пустой long poll не увеличивает задержку (1).
2. Повтор LLM и отклонённый вызов инструмента не искажают число фактических вызовов (2).
3. Ленивые сегменты Whisper занимают время, авария дочернего процесса не раскрывает речь (3).
4. Таймаут одновременно с отправкой ответа, отмена и повтор после рестарта не оставляют фоновой работы или второй записи (4).
5. Малая выборка, пропущенная метрика и ошибка не превращаются в быстрый успешный ответ (5).

---

## Границы измерения и проверки

`total` от возврата getUpdates до завершения handle, включая очередь и отправку. Это время бота. Сеть до получения пакета и отображение клиентом проверять отдельно секундомером владельца. Не сравнивать часы разных процессов. Внутри процесса использовать time.monotonic_ns(), переводить в мс при экспорте. Интервалы верхнего уровня — queue, download, stt, api, render, send. Вложенные decode/load/infer внутри stt и llm/tool внутри api показывать отдельно. Остаток = total минус длина объединения верхних интервалов. Не складывать перцентили. Фоновые действия в расчёт не входят.

Из корня в PowerShell 7. Перед каждым RED и GREEN пересобирать образ из текущих файлов. Для новых наборов использовать unittest с именем файла, например `Test-BotSuite test_latency`. RED означает падение конкретного assertion или отсутствие нового интерфейса при исправной сборке. GREEN означает OK без неожиданных пропусков. Фиксировать только перечисленные файлы через git add с явными путями и git diff --cached --check перед каждым git commit.

```powershell
function Test-BotSuite([string]$Suite) {
    docker build -q -f backend/Dockerfile.telegram -t lifeos82-check backend
    if ($LASTEXITCODE) { throw 'build failed' }
    docker run --rm --network none -w /srv/assistant/tests -e PYTHONPATH=/srv/assistant lifeos82-check python -m unittest -v $Suite
    if ($LASTEXITCODE) { throw 'suite failed' }
}
```

### 1. Время одного обновления и безопасный вывод

**Файлы** — создать `backend/app/latency.py`, `backend/tests/test_latency.py`. Изменить `backend/app/telegram/runner.py`, `backend/app/telegram/ingress.py`, `backend/app/telegram/client.py`, `backend/app/telegram/menu.py` и `backend/tests/test_telegram_runner.py`.

**Интерфейсы** — сохранить `TelegramRunner.handle(self, raw)`. В latency.py добавить `capture(start_ns: int) -> ContextManager[Timing]`, `span(stage: str) -> ContextManager[None]`, `record(stage: str, ns: int, count: int = 1) -> None`, `mark(outcome: str) -> None`, `Timing.summary(end_ns: int) -> dict`. ContextVar сбрасывать в finally, вне capture функции ничего не делают.

- [ ] Написать тесты с управляемыми часами и поддельным транспортом RunnerTests. Ниже и далее приведены ключевые проверки после подготовки сценария.

```python
# test_batch_wait_and_nested_spans — 20 ms ожидания, api 60, внутри llm 40, send 10
self.assertEqual((row["total_ms"], row["queue_ms"], row["other_ms"]), (100, 20, 10))
self.assertEqual((row["api_ms"], row["llm_ms"], row["send_ms"]), (60, 40, 10))
# test_private_attempt_only — чужой update, дубль, затем разрешённый текст с маркером
self.assertEqual(len(lines), 1)
self.assertNotIn("SECRET_CANARY", lines[0])
self.assertEqual(row["kind"], "text")
# test_context_reset_after_error — следующий ручной запрос
self.assertEqual(next_row["api_count"], 0)
```

- [ ] RED — `Test-BotSuite test_latency`, `Test-BotSuite test_telegram_runner`.
- [ ] Реализовать Timing с закрытыми наборами этапов, kind=text|voice|callback|other и outcome=ok|preview|clarification|timeout|error|uncertain|cancelled. Экспортировать только schema=1, kind, outcome, total_ms, other_ms и пары *_ms/*_count. Для непройденного этапа count=0, ms=null. Для потерянной вложенной статистики count=null и ms=null. Другие строки отбрасывать. Вложенные длительности из PIPE и HTTP сохранять как счётчики без координат на локальной шкале. Один выделенный INFO logger с префиксом LIFEOS_LATENCY, общий WARNING не снижать.
- [ ] В poll запомнить единое начало пакета после get_updates. Через контекст вокруг handle передать его до входа под lock в Ingress.handle, для прямого handle использовать время входа. Зафиксировать queue при получении lock. Разрешить вывод только после проверки владельца и pending из Store.begin. Завершать в finally после всех отправок, включая ошибки. Сохранить offset, retry, receipt и поведение исключений.
- [ ] Измерить BackendClient._request, отдельно сетевые вызовы send_message/send_document/answer_callback_query. В Menu._today_tasks, assistant, _preview замерять синхронное формирование строк, в runner.send сборку разметки и limit_text. Исключить ожидание API и отправки. Отмечать реальный исход, включая вопрос обычным текстом, fallback и отсутствие доставки. Не менять показанный текст.
- [ ] GREEN — повторить оба набора и `Test-BotSuite test_telegram_ingress`, `Test-BotSuite test_telegram_conversational`.
- [ ] Коммит `git commit -m "Measure authorized Telegram update latency without payloads"`.

### 2. Разложить запрос ассистента на вызовы модели и инструментов

**Файлы** — изменить `backend/app/agent/routes.py`, `backend/app/agent/service.py`, `backend/app/telegram/client.py`, `backend/app/latency.py`. Создать `backend/tests/test_agent_latency.py`.

**Интерфейсы** — в latency.py добавить `agent_header(timing: Timing) -> str` и `read_agent_header(value: str | None) -> None`. Формат X-LifeOS-Timing — пять десятичных целых через запятую, версия 1, llm_ns, llm_count, tool_ns, tool_count. Только ответ авторизованного POST /api/agent/run с mode. Тело ответа неизменно.

- [ ] Добавить тесты через agent_events с fake caller, Tool и MockTransport. Проверить route с подменённым advanced_turn и настоящий BackendClient.assistant.

```python
# test_retry_tool_and_final_answer — сбой, вызов инструмента, ответ
self.assertEqual((row["llm_count"], row["tool_count"]), (3, 1))
# test_invalid_arguments_never_execute
self.assertEqual(row["tool_count"], 0)
# test_bad_header_ignored — также старая версия API, мусор, отрицательные и слишком длинные числа
self.assertEqual(response.json(), original)
self.assertIsNone(row["llm_ms"])
# test_failure_resets_route_scope
self.assertEqual(next_header, "1,0,0,0,0")
```

- [ ] RED — `Test-BotSuite test_agent_latency`.
- [ ] В routes.run обернуть потребление генератора advanced_turn в capture. В service._model_turn измерять исполнение нестримингового callback, в _advanced_tool только tool.execute после валидации. Считать попытки с исключениями, не считать создание генератора. Единица измерения — вызов адаптера, внутренние HTTP-повторы провайдера отдельно не выводить.
- [ ] В BackendClient._request после успешного await self._read_response(response) разобрать заголовок из исходного response.headers, только для пути ассистента. Принимать до 96 ASCII символов, ровно пять полей указанной версии, каждое до 18 цифр. Ошибку формата игнорировать без логирования. При потерянном ответе вложенные времена неизвестны, при штатном отсутствии вызова в полном заголовке равны нулю.
- [ ] GREEN — повторить RED и `Test-BotSuite test_agent_runtime`, `Test-BotSuite test_latency`. Проверить неизменные лимиты, no-store и отсутствие заголовка в legacy-ветке.
- [ ] Коммит `git commit -m "Report model and tool timings for assistant requests"`.

### 3. Разделить загрузку аудио, декодирование и распознавание

**Файлы** — изменить `backend/app/telegram/voice.py`, `backend/app/telegram/whisper.py`, `backend/tests/test_telegram_voice.py`.

**Интерфейсы** — сохранить `WhisperProvider.__call__(self, path: Path, *, max_seconds: int) -> str` и `_transcribe(model_path: Path, audio_path: Path, max_seconds: int) -> str`. В whisper.py добавить `_read_result(stdout: bytes) -> str` с импортом чисел через record из задачи 1.

- [ ] Подменить _decode и WhisperModel, продвигать часы внутри итератора сегментов. Расширить тесты VoiceTests на аварийный stdout, таймаут и следующую запись.

```python
# test_lazy_inference_includes_iteration
self.assertEqual((row["decode_ms"], row["load_ms"], row["infer_ms"]), (2, 5, 13))
self.assertEqual(text, "проверка")
# test_corrupt_worker_output_is_private
with self.assertRaisesRegex(VoiceError, "^unavailable$"):
    _read_result(b"SECRET_CANARY")
self.assertNotIn("SECRET_CANARY", logs)
# test_timeout_then_text_and_voice
self.assertFalse(temp_path.exists())
self.assertEqual((timeout_row["outcome"], text_row["stt_count"], recovered), ("timeout", 0, "готово"))
```

- [ ] RED — `Test-BotSuite test_telegram_voice`.
- [ ] В VoiceProcessor.process замерить download(sink) вместе с get_file и весь вызов transcribe как stt. Пометить timeout и прочие VoiceError до перевода в пользовательское сообщение. busy означает отказ, ожидание не выдумывать.
- [ ] В дочернем main использовать capture, в _transcribe измерить _decode, конструктор модели и transcribe вместе с полным обходом segments. Передавать по существующему PIPE одну строку ASCII `1,decode_ns,load_ns,infer_ns\n`, затем UTF-8 текст. Проверить длину и формат чисел как в задаче 2, версии, UTF-8 и MAX_TRANSCRIPT. Сохранить коды выхода, фильтр окружения, stderr=DEVNULL, kill/wait. При обрыве показывать только доступное время stt. Не логировать PIPE.
- [ ] GREEN — повторить RED и `Test-BotSuite test_telegram_runner`. В изолированном voice-образе по инструкции Phase 7 проверить один синтетический Ogg/Opus с локальной моделью без сети. Ожидать три интервала внутри stt и удаление файла. Не использовать личные записи.
- [ ] Коммит `git commit -m "Separate voice download, decode, model load and inference timings"`.

### 4. Показать обработку долгого запроса

**Файлы** — изменить `backend/app/telegram/runner.py`, `backend/tests/test_telegram_runner.py`. Поскольку добавляется фоновая задача, проверить независимо её отмену и границу между повторной доставкой и записью.

**Интерфейсы** — в runner.py добавить `async def _typing(self, chat_id: int) -> None` и локальную для handle функцию `async def stop_typing() -> None`. Не менять сигнатуры Menu, Session и Ingress.

- [ ] В RunnerTests управлять ожиданием через asyncio.Event и подмену sleep. Проверить быстрый и медленный ответ, ошибку Telegram, голосовой timeout, отмену handle, чужой чат, callback и повтор с тем же Store после пересоздания runner.

```python
# test_fast_unauthorized_duplicate_and_callback_skip_typing
bot.send_chat_action.assert_not_awaited()
# test_slow_voice_stops_before_reply — повторить с timeout и ошибкой статуса
self.assertEqual(order, ["typing", "stopped", "send"])
self.assertEqual(bot.send_message.await_count, 1)
# test_cancel_then_replay_after_restart — один подтверждённый callback
self.assertTrue(typing_task.done())
self.assertEqual(backend.apply.await_count, 1)
```

- [ ] RED — `Test-BotSuite test_telegram_runner`.
- [ ] Только внутри разрешённого handle_message для текста/голоса запустить одну задачу с задержкой 0,7 с. Вызывать send_chat_action(action="typing", request_timeout=2) с паузой 4 с между попытками. Ошибка статуса завершает только индикацию, без повторного запуска обработчика. Не перехватывать отмену родителя.
- [ ] Перед первым send или send_file и в finally вокруг обработки вызвать идемпотентный stop_typing с cancel и ожиданием завершения. Исключить поздний сигнал после ответа. При отсутствии отправки статус истечёт сам, проверить фактическое исчезновение в Telegram. Не добавлять сообщения-заглушки, новые записи SQLite или второй poller.
- [ ] GREEN — повторить RED и наборы test_telegram_ingress, test_telegram_voice, test_telegram_conversational через Test-BotSuite. Независимые проверки должны подтвердить отсутствие незавершённых задач, изменений авторизации, offset и повторов команд.
- [ ] Коммит `git commit -m "Show temporary typing feedback during slow Telegram requests"`.
- [ ] Выполнить техническую проверку и запуск ниже. Остановиться для личного теста. Замеры для отчёта собирать в том же сеансе. До отзыва владельца не переходить к дальнейшей разработке.

### 5. Отчёт и решение по результатам личного теста

**Файлы** — создать `docs/lifeos/phase8-2-verification.md`, обновить `PROJECT_STATE.md`. Расчёт одноразовый, без нового сервиса или постоянного хранилища. Для проверки использовать временный локальный Python-скрипт вне Git.

**Интерфейсы** — `stats(values: list[float | None]) -> tuple[int, float | None, float | None]` для каждого этапа и группы. Источник — строки LIFEOS_LATENCY схемы 1 и порядковые номера из протокола ниже.

- [ ] RED — через `python $check` запустить временный файл с заглушкой stats, возвращающей (0, None, None). Ожидать AssertionError.

```python
def test_observed_only():
    assert stats([None, 0, 10, 20, 30]) == (4, 15, 30)
    assert stats(list(range(1, 21))) == (20, 10.5, 19)
    assert stats([None]) == (0, None, None)
test_observed_only()
```

- [ ] Использовать statistics.median и отсортированный ряд с индексом ceil(0.95*n)-1. Пропуски исключать по каждому столбцу, при n=0 выводить «нет данных». Повторить `python $check`, ожидать код 0.
- [ ] Сверить число запусков, попыток, доставленных ответов, уточнений, ошибок и пропусков. Таймауты и ретраи показывать отдельно от успешных одиночных запросов. Уточнения измерять до первого вопроса, отмечать отдельно от правильных карточек. При неоднозначном сопоставлении повторить пробу. Для каждой группы указать n, median/p95 total и этапов, числа вызовов, точность каждого поля, долю уточнений. При n<20 пометить p95 как максимум малой выборки.
- [ ] Записать коммит запуска, конфигурацию без секретов, условия, ограничения и вывод по парным измерениям. Выделить самый затратный участок по отдельным запросам или явно указать, каких данных недостаточно для 8.5. Не переносить синтетические цифры 8.1 в текущий baseline. Проверить отчёт и состояние через `git diff --check` и чтение staged diff.
- [ ] Коммит `git commit -m "Document Phase 8.2 latency and owner acceptance evidence"`. Разделить в PROJECT_STATE техническую готовность, фактическое решение владельца и семидневный пилот.

## Техническая проверка и запуск dev

- [ ] После задачи 4 проверить весь no-key набор на новом Compose-проекте. В чистом PowerShell 7 без унаследованных секретов задать случайный одноразовый LIFEOS_OWNER_TOKEN, пустой OPENROUTER_API_KEY, свободный API_PORT и отдельный временный env на основе .env.example. Ниже $testEnv — путь к нему. Не использовать рабочий .env. Не запускать Telegram в этом проекте.

```powershell
$project = "lifeos82-verify-" + [guid]::NewGuid().ToString("N").Substring(0,8)
$dc = @('compose','--env-file',$testEnv,'-p',$project)
docker @dc up --build --wait -d api
docker @dc exec -T api python -c "import os; assert not os.getenv('OPENROUTER_API_KEY')"
docker @dc exec -T api python -m unittest discover -s tests -q
docker @dc exec -T api python -m unittest discover -s tests -p test_telegram_no_key.py -v
```

- [ ] Проверять код выхода каждой команды до следующей. Записать фактическое число тестов и пропусков, убедиться в запуске PostgreSQL-сценария. В дополнение выполнить целевые наборы задач 1–4 в Telegram-образе с отключённой сетью. Проверить захваченные логи тестов API и бота на синтетические маркеры текста, токена, пути аудио и исключения без вывода совпадений. При утечке блокировать живой запуск.
- [ ] Для личного теста согласовать установку и профиль по [инструкции](../../lifeos/local-operations.md). Проверить git rev-parse --short HEAD, git status, активные контейнеры, единственность poller, сохранность томов, резервную копию существующей установки и отсутствие смены схемы. Через `ops/lifeos.ps1` выполнить Validate, Start с пересборкой и -Telegram, Status с теми же ProjectName, EnvFile и применимым OverrideFile. Проверить готовность API и poller. Не печатать приватные значения. Оставить актуальный dev запущенным.
- [ ] Сообщить владельцу фактический коммит, состояние запуска и пять сценариев ниже. При замечаниях исправлять только 8.2, повторять затронутые проверки и запуск. При изменении кода обновить замеры затронутых групп и повторить полную проверку финальной версии перед публикацией.
- [ ] После приёмки проверить исходящие коммиты и файлы на секреты и личные данные, публиковать проверенный dev по AGENTS.md без force, сверить origin/dev. Без явного принятия не считать UX готовым и не начинать 8.3.

## Протокол личного теста и baseline

1. Быстрые /start и /tasks дают штатный ответ без служебного сообщения.
2. Короткая команда «Создай задачу Проверить макет завтра в 19:00» текстом и голосом. Сверить название, локальную дату и время, отменить карточку.
3. Длинный вариант «Пожалуйста, создай для меня задачу с названием Проверить макет и поставь срок на завтра в 19:00» обоими способами. Проверить те же поля и число уточнений. Не подтверждать запись.
4. На долгом голосовом запросе проверить «печатает», затем обычный ответ и исчезновение статуса. Сразу отправить текст, проверить порядок и отсутствие дублей. Эту пару считать отдельной проверкой очереди.
5. На изолированном тестовом профиле с контролируемой недоступностью провайдера проверить ошибку, исчезновение статуса и следующий /tasks. Не отключать рабочие сервисы ради воспроизведения. Если живой таймаут недоступен, отдельно указать автоматическую проверку и пробел в живой.

Предложенная стартовая выборка — четыре серии (две длины × два канала), в каждой первый запрос после перезапуска только API и бота (cold), затем пять повторов без рестарта (warm), всего 24. Перезапуски только в согласованном окне, без смены томов. Проверять готовность без прогрева диалогом. Не пересекать локальную полночь. Отменять карточки и завершать уточнения перед следующей пробой. Не сохранять аудио. Вручную сопоставлять по порядку, без параллельного трафика. Отмечать маршрут по вызовам, отдельно детерминированный и модельный. Длинная формулировка может изменить маршрут, разницу нельзя приписывать одной длине.

Cold/warm относятся к процессам бота и API. Whisper запускается заново на каждый клип, прогрев внешнего провайдера неизвестен. Для каждой пробы записывать только номер, группу, секунды от отправки до видимого ответа, флаги совпадения названия/даты/времени и уточнения. Сравнить произнесённое с показанной расшифровкой и карточкой отдельно. Не считать непоказанное поле правильным. При отсутствии реального STT, LLM или владельца указать недостающие группы, сохранить статус живой проверки открытым.
