from datetime import UTC, date, datetime
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import httpx

from app import latency
from app.telegram.menu import Menu
from app.telegram.conversation import deadline
from app.telegram.presentation import show_date


class ConversationalMenuTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = SimpleNamespace(read=AsyncMock(), assistant=AsyncMock())
        self.session = SimpleNamespace(backend=self.api, execute=AsyncMock(),
                                       issue=Mock(return_value='write'), issue_ui=Mock(return_value='ui'),
                                       bind=Mock(), invalidate=Mock())
        self.send = AsyncMock(return_value=6)
        self.menu = Menu(self.send, AsyncMock(), clock=lambda: datetime(2026, 12, 27, 21, tzinfo=UTC))
        self.api.read.return_value = httpx.Response(200, json={'timezone': 'Asia/Novosibirsk'})

    def action(self):
        return json.loads(self.session.issue.call_args.args[0]._encoded)['body']['actions'][0]

    async def test_spoken_evening_with_truncated_endings_has_one_exact_deadline(self):
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'answer', 'answer': 'Ответ'})
        for phrase in ('Создая задачу купить продукты после завтра в 8 вечер.',
                       'Создай задачу купить продукты послезавтра в восемь вечера.'):
            await self.menu.converse(phrase, self.session, voice=True)
            prompt = self.send.await_args.args[0]
            self.assertIn(phrase, prompt)
            self.assertEqual(prompt.count('Срок:'), 1)
            self.assertIn('30 декабря 2026, 20:00', prompt)
            self.assertEqual(self.action()['data'], {'title': 'купить продукты', 'due_at': '2026-12-30T20:00:00+07:00'})
        self.api.assistant.assert_not_called()
        self.session.execute.assert_not_awaited()

    async def test_garbled_voice_hour_preserves_title_until_explicit_time(self):
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'answer', 'answer': 'Ответ'})
        phrase = 'Создаю задачу проверить макет завтра всеми.'
        await self.menu.converse(phrase, self.session, voice=True)
        prompt = self.send.await_args.args[0]
        self.assertIn('Уточните время на 29.12', prompt)
        self.assertNotIn('07:00', prompt)
        self.assertNotIn('19:00', prompt)
        self.session.issue.assert_not_called()
        await self.menu.text('07:15', self.session)
        self.assertEqual(self.action()['data'], {'title': 'проверить макет', 'due_at': '2026-12-29T07:15:00+07:00'})
        self.api.assistant.assert_not_called()
        self.session.execute.assert_not_awaited()

    async def test_unrecognized_voice_hour_asks_without_guessing_and_keeps_new_day(self):
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'error', 'error': {'code': 'timeout'}})
        await self.menu.converse('Создай задачу проверить макет завтра в 7.', self.session, voice=True)
        phrase = 'Давай создай задачу на послезавтра, всем вечера.'
        await self.menu.converse(phrase, self.session, voice=True)
        prompt = self.send.await_args.args[0]
        self.assertIn(phrase, prompt)
        self.assertIn('Уточните время на 30.12', prompt)
        self.assertNotIn('19:00', prompt)
        self.assertNotIn('07:00', prompt)
        self.session.issue.assert_not_called()
        await self.menu.text('20:30', self.session)
        self.assertIn('Как назвать задачу на 30 декабря 2026, 20:30', self.send.await_args.args[0])
        await self.menu.text('Презентация', self.session)
        self.assertEqual(self.action()['data'], {'title': 'Презентация', 'due_at': '2026-12-30T20:30:00+07:00'})
        self.api.assistant.assert_not_called()
        self.session.execute.assert_not_awaited()

    async def test_split_relative_day_with_pause_replaces_voice_question(self):
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'error', 'error': {'code': 'timeout'}})
        await self.menu.converse('Давай создай задачу на послезавтра, всем вечера.', self.session, voice=True)
        phrase = 'Давай создать задачу, но после завтра, в 7 часов вечера.'
        await self.menu.converse(phrase, self.session, voice=True)
        prompt = self.send.await_args.args[0]
        self.assertIn(phrase, prompt)
        self.assertIn('Как назвать задачу на 30 декабря 2026, 19:00', prompt)
        self.session.issue.assert_not_called()
        await self.menu.text('Презентация', self.session)
        self.assertEqual(self.action()['data'], {'title': 'Презентация', 'due_at': '2026-12-30T19:00:00+07:00'})
        self.api.assistant.assert_not_called()
        self.session.execute.assert_not_awaited()

    async def test_voice_pauses_do_not_change_title_or_absorb_multiple_tasks(self):
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'answer', 'answer': 'Ответ'})
        await self.menu.converse('Создай задачу проверить макет, на после завтра, в семь вечера.', self.session, voice=True)
        self.assertEqual(self.action()['data'], {'title': 'проверить макет', 'due_at': '2026-12-30T19:00:00+07:00'})
        self.api.assistant.assert_not_called()
        phrase = 'Создай задачи проверить макет и отправить отчёт послезавтра, в семь вечера.'
        await self.menu.converse(phrase, self.session, voice=True)
        self.api.assistant.assert_awaited_once_with(phrase, mode='auto')
        self.session.issue.assert_called_once()

    async def test_fresh_voice_task_keeps_only_its_own_deadline_and_asks_for_title(self):
        await self.menu.converse('Создай задачу проверить макет завтра в 7.', self.session, voice=True)
        self.assertIn('07:00 или 19:00', self.send.await_args.args[0])
        with latency.capture(0) as timing:
            await self.menu.converse('Давай создай задачу на послезавтра в 7 вечера.', self.session, voice=True)
        prompt = self.send.await_args.args[0]
        self.assertIn('Как назвать', prompt)
        self.assertIn('30 декабря 2026, 19:00', prompt)
        self.assertNotIn('макет', prompt)
        self.assertEqual(timing.outcome, 'clarification')
        self.session.issue.assert_not_called()
        await self.menu.text('Сверить отчёт', self.session)
        self.assertEqual(self.action()['data'], {'title': 'Сверить отчёт', 'due_at': '2026-12-30T19:00:00+07:00'})
        self.api.assistant.assert_not_called()
        self.session.execute.assert_not_awaited()

    async def test_dated_title_prompt_can_be_replaced_or_cancelled(self):
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'error'})
        await self.menu.text('Создай задачу на завтра', self.session)
        self.assertIn('Как назвать', self.send.await_args.args[0])
        await self.menu.text('Отмена', self.session)
        self.assertFalse(self.menu.interaction.active())
        await self.menu.text('Давай, создай задачу на завтра', self.session)
        await self.menu.text('Давай создай задачу Проверить план послезавтра в 08:00', self.session)
        self.assertEqual(self.action()['data'], {'title': 'Проверить план', 'due_at': '2026-12-30T08:00:00+07:00'})
        self.session.execute.assert_not_awaited()

    async def test_time_only_followup_keeps_the_old_title(self):
        await self.menu.converse('Создай задачу Макет завтра в 7', self.session, voice=True)
        await self.menu.converse('Давай на послезавтра в семь вечера.', self.session, voice=True)
        self.assertEqual(self.action()['data'], {'title': 'Макет', 'due_at': '2026-12-30T19:00:00+07:00'})
        self.session.execute.assert_not_awaited()

    async def test_spoken_hour_units_work_without_model(self):
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'error'})
        for value, expected in [('7 часов вечера', '19:00'), ('семь часов вечера', '19:00'),
                                ('7 часов утра', '07:00'), ('три часа дня', '15:00'),
                                ('один час дня', '13:00')]:
            with self.subTest(value=value):
                phrase = f'Создай задачу проверить макет завтра в {value}.'
                await self.menu.converse(phrase, self.session, voice=True)
                self.api.assistant.assert_not_awaited()
                self.assertEqual(self.action()['data'], {'title': 'проверить макет',
                                                         'due_at': f'2026-12-29T{expected}:00+07:00'})
                self.assertIn(phrase, self.send.await_args.args[0])
                self.session.execute.assert_not_awaited()

    def test_hour_units_keep_calendar_day_and_do_not_consume_duration(self):
        today = date(2026, 12, 31)
        self.assertEqual(deadline('завтра в семь часов вечера', today, UTC),
                         {'due_at': '2027-01-01T19:00:00+00:00'})
        with self.assertRaises(ValueError):
            deadline('завтра на 7 часов', today, UTC)
        with self.assertRaises(ValueError):
            deadline('завтра 7 часов', today, UTC)

    async def test_voice_single_action_with_plural_noun_and_pause(self):
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'answer', 'answer': 'Уточните'})
        for phrase in ('Создай задачи, проверить макет завтра в 7 вечера.',
                       'Добавь задачи: проверить макет, завтра в 19:00.',
                       'Создай задачу, проверить макет завтра в семь вечера.',
                       'Создаю задачи проверить макет завтра в 19.00.'):
            with self.subTest(phrase=phrase):
                self.api.assistant.reset_mock()
                self.menu.interaction.set('clarification', {'request': 'old', 'question': 'Когда?'})
                await self.menu.converse(phrase, self.session, voice=True)
                self.api.assistant.assert_not_awaited()
                self.assertEqual(self.action()['data'], {'title': 'проверить макет',
                                                         'due_at': '2026-12-29T19:00:00+07:00'})
                self.assertIn(phrase, self.send.await_args.args[0])
                self.session.execute.assert_not_awaited()

    async def test_voice_plural_does_not_merge_lists_or_change_text_routing(self):
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'answer', 'answer': 'Ответ'})
        for phrase, voice in [('Создай задачи, проверить макет завтра в 7 вечера.', False),
                              ('Создай задачи проверить макет и написать отчёт завтра', True),
                              ('Создай задачи: проверить макет, отправить письмо завтра', True),
                              ('Создай задачи проверить макет отправить отчёт завтра', True),
                              ('Создай задачи проверить макет сегодня и отчёт завтра', True),
                              ('Создай задачи: макет, отчёт завтра', True),
                              ('Создай задачи, проверить макет завтра?', True),
                              ('Создай задачи, проверить макет', True)]:
            with self.subTest(phrase=phrase):
                await self.menu.converse(phrase, self.session, voice=voice)
                self.api.assistant.assert_awaited_with(phrase, mode='auto')
        self.session.issue.assert_not_called()
        self.session.execute.assert_not_awaited()

    async def test_voice_first_person_task_keeps_evening_and_original_transcript(self):
        phrase = 'Создаю задачу проверить макет завтра в 7 вечера.'
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'error'})
        for kind in ('', 'due'):
            with self.subTest(kind=kind):
                self.menu.interaction.set(kind, {'title': 'old'})
                await self.menu.converse(phrase, self.session, voice=True)
                self.api.assistant.assert_not_awaited()
                self.assertEqual(self.action()['data'], {'title': 'проверить макет',
                                                         'due_at': '2026-12-29T19:00:00+07:00'})
                self.assertIn(phrase, self.send.await_args.args[0])
                self.session.execute.assert_not_awaited()

    async def test_first_person_variant_is_limited_to_dated_voice_requests(self):
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'answer', 'answer': 'Ответ'})
        for text, voice in [('Создаю задачу Макет завтра в 7 вечера', False),
                            ('Создаю задачу Макет', True), ('Создаю задачу Макет завтра?', True)]:
            await self.menu.converse(text, self.session, voice=voice)
            self.api.assistant.assert_awaited_with(text, mode='auto')
        self.session.issue.assert_not_called()

    async def test_model_failure_metrics_allow_only_known_codes(self):
        for code, expected in [('invalid_frame', 'invalid_frame'), ('SECRET_CANARY', 'unknown')]:
            self.api.assistant.return_value = httpx.Response(200, json={
                'status': 'error', 'error': {'code': code, 'message': 'SECRET_CANARY'},
            })
            with latency.capture(0) as timing:
                await self.menu.converse('SECRET_CANARY', self.session, voice=True)
            row = timing.summary(1)
            self.assertEqual(row['assistant_error'], expected)
            self.assertNotIn('SECRET_CANARY', str(row))

    async def test_dotted_voice_time_keeps_date_and_requires_explicit_hour(self):
        with latency.capture(0) as timing:
            await self.menu.converse('Создай задачу Проверить макет завтра в 7.00.', self.session, voice=True)
        question = self.send.await_args.args[0]
        self.assertIn('07:00', question)
        self.assertIn('19:00', question)
        self.assertNotIn('годом', question)
        self.assertEqual(timing.outcome, 'clarification')
        self.session.issue.assert_not_called()
        await self.menu.text('19:00', self.session)
        self.assertEqual(self.action()['data'], {'title': 'Проверить макет', 'due_at': '2026-12-29T19:00:00+07:00'})
        self.api.assistant.assert_not_called()
        self.session.execute.assert_not_awaited()

    async def test_explicit_times_and_dates_remain_distinct(self):
        for value, expected in [('7.00 вечера', '19:00'), ('7.00 утра', '07:00'), ('19.05', '19:05'),
                                ('семь вечера', '19:00'), ('07:00', '07:00')]:
            with self.subTest(value=value):
                await self.menu.converse(f'Создай задачу Макет завтра в {value}', self.session, voice=True)
                self.assertEqual(self.action()['data'], {'title': 'Макет',
                                 'due_at': f'2026-12-29T{expected}:00+07:00'})
        self.assertEqual(deadline('7.05', date(2026, 12, 28), UTC), {'due_date': '2027-05-07'})
        self.assertEqual(deadline('завтра в 7.00', date(2026, 12, 28), UTC),
                         {'due_at': '2026-12-29T07:00:00+00:00'})

    async def test_new_request_replaces_pending_deadline_or_model_question(self):
        request = 'Пожалуйста, создай для меня задачу с названием Макет и поставь срок на завтра в 19:00'
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'answer', 'answer': 'Ответ'})
        for kind in ('due', 'edit_due', 'clarification', 'preview_edit'):
            with self.subTest(kind=kind):
                self.menu.interaction.set(kind, {'title': 'old', 'request': 'old', 'question': 'Когда?'}, 'prior')
                self.api.assistant.reset_mock()
                self.session.invalidate.reset_mock()
                await self.menu.text(request, self.session)
                self.api.assistant.assert_awaited_once_with(request, mode='auto')
                self.session.invalidate.assert_called_once_with('prior')
        self.session.execute.assert_not_awaited()

    async def test_new_task_replaces_voice_question_without_start(self):
        await self.menu.converse('Создай задачу Старое завтра в 7.00', self.session, voice=True)
        await self.menu.text('Создай задачу Новое послезавтра в 09:00', self.session)
        self.assertEqual(self.action()['data'], {'title': 'Новое', 'due_at': '2026-12-30T09:00:00+07:00'})
        self.session.execute.assert_not_awaited()

    async def test_dotted_time_reply_preserves_reviewed_date(self):
        await self.menu.converse('Создай задачу Макет завтра в 7.00', self.session, voice=True)
        await self.menu.text('19.00', self.session)
        self.assertEqual(self.action()['data']['due_at'], '2026-12-29T19:00:00+07:00')
        self.assertIsNone(self.menu.interaction.pending_day)

    async def test_short_imperative_is_still_a_followup(self):
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'answer', 'answer': 'Ответ'})
        context = {'request': 'Предыдущий запрос', 'question': 'На какой день?'}
        for reply in ('Поставь на вторник', 'Покажи за вчера', 'Поставь 19:00', 'Покажи вчера'):
            self.menu.interaction.set('clarification', context)
            await self.menu.text(reply, self.session)
            self.api.assistant.assert_awaited_with(reply, mode='auto', continuation=context)
        await self.menu.converse('Создай задачу Макет завтра в 7.00', self.session, voice=True)
        await self.menu.text('Поставь на 19:00', self.session)
        self.assertEqual(self.action()['data']['due_at'], '2026-12-29T19:00:00+07:00')

    async def test_voice_revision_does_not_guess_evening(self):
        await self.menu.text('Создай задачу Макет завтра в 18:00', self.session)
        await self.menu.converse('Перенеси на завтра в 7.00', self.session, voice=True)
        self.assertIn('07:00', self.send.await_args.args[0])
        self.assertIn('19:00', self.send.await_args.args[0])
        self.session.issue.assert_called_once()
        await self.menu.text('19:00', self.session)
        self.assertEqual(self.action()['data']['due_at'], '2026-12-29T19:00:00+07:00')

    async def test_transcribed_task_resolves_weekday_and_can_replace_time(self):
        await self.menu.converse('Добавь задачу подготовить резюме на вторник к 8 утра', self.session, voice=True)
        self.assertIn('29 декабря 2026', self.send.await_args.args[0])
        self.assertIn('08:00', self.send.await_args.args[0])
        self.assertNotIn('create_task', self.send.await_args.args[0])
        self.assertEqual(self.action()['data']['due_at'], '2026-12-29T08:00:00+07:00')
        previous = self.session.issue.call_args.kwargs['group']
        await self.menu.text('Перенеси её на 10', self.session)
        self.session.invalidate.assert_called_once_with(previous)
        self.assertEqual(self.action()['data']['due_at'], '2026-12-29T10:00:00+07:00')
        self.assertNotEqual(self.session.issue.call_args.kwargs['group'], previous)
        self.session.execute.assert_not_awaited()

    async def test_manual_wizard_can_create_without_deadline_or_model(self):
        await self.menu.text('Добавить задачу', self.session)
        await self.menu.text('Подготовить резюме', self.session)
        self.assertIn('Без срока', [label for label, _ in self.send.await_args.kwargs['buttons']])
        action = self.session.issue_ui.call_args_list[0].args[0]
        await self.menu.callback(self.session, action)
        self.assertEqual(self.action(), {'operation': 'create_task', 'data': {'title': 'Подготовить резюме'}})
        self.api.assistant.assert_not_called()
        self.session.execute.assert_not_awaited()

    async def test_model_clarification_keeps_one_prior_turn_and_quotes_voice(self):
        self.api.assistant.side_effect = [
            httpx.Response(200, json={'status': 'clarification',
                                     'clarification': {'code': 'owner_clarification_required',
                                                       'message': 'На какой день?'}}),
            httpx.Response(200, json={'status': 'answer', 'answer': 'Ответ'}),
        ]
        await self.menu.converse('Покажи список по проекту', self.session, voice=True)
        self.assertIn('Распознано', self.send.await_args.args[0])
        await self.menu.text('На вторник', self.session)
        self.api.assistant.assert_awaited_with('На вторник', mode='auto',
                                              continuation={'request': 'Покажи список по проекту',
                                                            'question': 'На какой день?'})

    async def test_today_query_uses_real_tasks_without_model_or_plan(self):
        rows = [
            {'title': 'Дневная', 'status': 'todo', 'priority': 'high', 'due_date': '2026-12-28', 'due_at': None},
            {'title': 'Когда-нибудь', 'status': 'todo', 'priority': 'normal', 'due_date': None, 'due_at': None},
            {'title': 'Другая дата', 'status': 'todo', 'priority': 'normal', 'due_date': '2026-12-29', 'due_at': None},
        ]
        self.api.read.side_effect = [httpx.Response(200, json={'timezone': 'Asia/Novosibirsk'}),
                                     httpx.Response(200, json=rows)]
        await self.menu.converse('Какие у меня сегодня задачи?', self.session, voice=True)
        message = self.send.await_args.args[0]
        self.assertIn('Дневная', message)
        self.assertIn('Без срока', message)
        self.assertNotIn('Другая дата', message)
        self.api.assistant.assert_not_called()

    async def test_event_routes_to_auto_and_renders_exact_local_time(self):
        action = {'operation': 'create_event', 'data': {'title': 'Звонок с Олей',
                  'start_at': '2026-12-29T07:30:00Z', 'end_at': '2026-12-29T08:30:00Z'}}
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'preview', 'preview': {'actions': [action]}})
        await self.menu.text('Поставь на вторник звонок с Олей в 14:30 на час', self.session)
        self.api.assistant.assert_awaited_once_with('Поставь на вторник звонок с Олей в 14:30 на час', mode='auto')
        shown = self.send.await_args.args[0]
        self.assertIn('14:30', shown)
        self.assertIn('15:30', shown)
        self.assertNotIn('start_at', shown)
        self.session.execute.assert_not_awaited()

    def test_deadlines_clarify_missing_civil_time_and_resolve_next_year(self):
        zone = ZoneInfo('Europe/Berlin')
        self.assertEqual(deadline('5 января', date(2026, 12, 28), zone), {'due_date': '2027-01-05'})
        with self.assertRaisesRegex(ValueError, 'перевода часов'):
            deadline('2026-03-29 в 02:30', date(2026, 3, 28), zone)
        with self.assertRaisesRegex(ValueError, 'Уточните ночное'):
            deadline('завтра в 11 ночи', date(2026, 12, 28), zone)

    async def test_reopening_task_list_retires_old_navigation_buttons(self):
        timezone = httpx.Response(200, json={'timezone': 'Asia/Novosibirsk'})
        rows = httpx.Response(200, json=[{'id': 42, 'title': 'Задача', 'status': 'todo', 'priority': 'normal'}])
        self.api.read.side_effect = [timezone, rows, timezone, rows]
        await self.menu.text('Задачи', self.session)
        first = self.session.issue_ui.call_args.kwargs['group']
        await self.menu.text('Задачи', self.session)
        self.session.invalidate.assert_called_once_with(first)
        self.assertNotEqual(first, self.session.issue_ui.call_args.kwargs['group'])

    async def test_existing_note_action_uses_versioned_memory_route(self):
        tag = '"' + 'a' * 64 + '"'
        action = {'operation': 'update_note', 'target_id': 42, 'if_match': tag, 'data': {'body': 'Новое содержание'}}
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'preview', 'preview': {'actions': [action]}})
        self.api.read.return_value = httpx.Response(200, json={'id': 42, 'title': 'Рабочая заметка'},
                                                   headers={'ETag': tag})
        await self.menu.text('/ai command Обнови рабочую заметку', self.session)
        self.api.read.assert_awaited_once_with('/api/memory/notes/42', params=None)
        self.assertIn('Рабочая заметка', self.send.await_args.args[0])
        self.assertEqual(self.action(), action)

    def test_receipt_without_cached_timezone_shows_explicit_offset(self):
        self.assertIn('19:00 (UTC+03:00)', show_date('2026-12-29T19:00:00+03:00'))

    async def test_learning_preview_uses_document_titles_and_paginates(self):
        tag = '"' + 'a' * 64 + '"'
        action = {'operation': 'update_learning_topic', 'target_id': 9, 'if_match': tag,
                  'data': {'linked_document_ids': [201]}}
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'preview', 'preview': {'actions': [action]}})
        self.api.read.side_effect = [
            httpx.Response(200, json={'id': 9, 'title': 'SQL'}, headers={'ETag': tag}),
            httpx.Response(200, json=[{'id': n, 'title': str(n)} for n in range(1, 201)]),
            httpx.Response(200, json=[{'id': 201, 'title': 'Учебный документ'}]),
        ]
        await self.menu.text('/ai command Привяжи учебный документ к SQL', self.session)
        self.assertIn('Учебный документ', self.send.await_args.args[0])
        self.assertEqual(self.action(), action)
