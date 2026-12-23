from datetime import UTC, datetime
import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

import httpx

from app.telegram.menu import Menu, _pretty


class MenuTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = SimpleNamespace(read=AsyncMock(), assistant=AsyncMock())
        self.session = SimpleNamespace(backend=self.api, execute=AsyncMock(return_value=httpx.Response(200, json={})),
                                       issue=Mock(return_value='token'), issue_ui=Mock(return_value='ui'),
                                       bind=Mock(), invalidate=Mock())
        self.send = AsyncMock(return_value=123)
        self.send_file = AsyncMock()
        self.menu = Menu(self.send, self.send_file, clock=lambda: datetime(2026, 12, 21, 21, tzinfo=UTC))

    async def test_manual_task_command_never_calls_model(self):
        await self.menu.text('/add Подготовиться к собеседованию', self.session)
        self.api.assistant.assert_not_called()
        action, = json.loads(self.session.execute.await_args.args[0]._encoded)['body']['actions']
        self.assertEqual(action, {'operation': 'create_task', 'data': {'title': 'Подготовиться к собеседованию'}})

    async def test_day_uses_owner_timezone(self):
        self.api.read.side_effect = [
            httpx.Response(200, json={'timezone': 'Asia/Novosibirsk'}),
            httpx.Response(200, json={'items': [{'title': 'SQL'}], 'revision': 1}),
            httpx.Response(200, json=[{'events': []}]),
        ]
        await self.menu.text('План и календарь', self.session)
        self.assertEqual(self.api.read.await_args_list[1].args[0], '/api/plans/2026-12-22')
        self.assertIn('SQL', self.send.await_args.args[0])
        self.api.assistant.assert_not_called()

    async def test_assistant_shows_exact_preview_before_binding_button(self):
        action = {'operation': 'create_task', 'data': {'title': 'SQL', 'due_date': '2026-12-22'}}
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'preview', 'preview': {'actions': [action]}})
        await self.menu.text('/ai command Добавь SQL', self.session)
        self.api.assistant.assert_awaited_once_with('Добавь SQL', mode='command')
        self.session.execute.assert_not_awaited()
        shown = self.send.await_args.args[0]
        self.assertIn('SQL', shown)
        self.assertIn('22 декабря 2026', shown)
        self.assertEqual(json.loads(self.session.issue.call_args.args[0]._encoded)['body']['actions'], [action])
        self.session.bind.assert_any_call('token', 123)
        self.assertEqual(self.session.bind.call_count, 3)

    async def test_voice_transcript_is_text_assistant_input_even_when_it_starts_with_slash(self):
        self.api.assistant.return_value = httpx.Response(200, json={'status': 'error', 'error': {'code': 'no_key'}})
        await self.menu.assistant('/add SQL', self.session)
        self.api.assistant.assert_awaited_once_with('/add SQL', mode='auto')
        self.session.execute.assert_not_awaited()
        self.assertIn('«Задачи»', self.send.await_args.args[0])

    async def test_export_uses_exact_offset_and_exposes_next_page(self):
        self.api.read.return_value = httpx.Response(200, content=b'synthetic,csv\n', headers={'X-Next-Offset': '100'})
        await self.menu.text('/export tasks csv offset=50', self.session)
        self.api.read.assert_awaited_once_with('/api/export/tasks', params={'format': 'csv', 'offset': 50})
        self.send_file.assert_awaited_once_with('lifeos-tasks.csv', b'synthetic,csv\n')
        self.assertIn('/export tasks csv offset=100', self.send.await_args.args[0])

    async def test_reminder_reference_opens_exact_record_without_a_date_window_or_page(self):
        for command, path in (('/event 42', '/api/events/42'), ('/task 42', '/api/tasks/42'),
                              ('/topic 42', '/api/learning/topics/42')):
            with self.subTest(command=command):
                self.api.read.reset_mock()
                self.api.read.return_value = httpx.Response(200, json={
                    'id': 42, 'title': 'Точное напоминание', 'status': 'scheduled',
                    'start_at': '2026-12-27T09:00:00Z',
                })
                await self.menu.text(command, self.session)
                self.api.read.assert_awaited_once_with(path, params=None)
                self.assertIn('Точное напоминание', self.send.await_args.args[0])

    def test_preview_json_distinguishes_directional_controls_from_literal_escapes(self):
        controlled = {'title': 'SQL\u202eопасно'}
        literal = {'title': r'SQL\u202eопасно'}
        one, two = _pretty(controlled), _pretty(literal)
        self.assertNotEqual(one, two)
        self.assertNotIn('\u202e', one)
        self.assertEqual((json.loads(one), json.loads(two)), (controlled, literal))

    async def test_inbox_opens_reminders_without_delivery_opt_in(self):
        self.api.read.return_value = httpx.Response(200, json=[
            {'id': 42, 'kind': 'event_reminder', 'entity_id': 9, 'state': 'pending'},
        ])
        await self.menu.text('/inbox', self.session)
        self.api.read.assert_awaited_once_with('/api/notifications', params={'limit': 12})
        self.assertIn('/event 9', self.send.await_args.args[0])
