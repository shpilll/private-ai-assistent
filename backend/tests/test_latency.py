import asyncio
from datetime import UTC, datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app import latency
from app.telegram.ingress import Ingress, OwnerIdentity, Update
from app.telegram.menu import Menu
from app.telegram.runner import TelegramRunner, TelegramTransient, telegram_call
from app.telegram.state import Store


class LatencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_next_poll_age_is_separate_from_local_queue(self):
        def update(uid, when):
            message = SimpleNamespace(from_user=SimpleNamespace(id=7), chat=SimpleNamespace(id=7, type='private'),
                                      message_id=uid, text='/tasks', voice=None, date=datetime.fromtimestamp(when, UTC))
            return SimpleNamespace(update_id=uid, message=message, callback_query=None)

        batches = [[update(1, 1000)], [update(2, 1002), update(3, 1005)], asyncio.CancelledError]
        bot = SimpleNamespace(id=33, get_updates=AsyncMock(side_effect=batches))
        with TemporaryDirectory() as tmp:
            runner = TelegramRunner(bot, Ingress(OwnerIdentity(7, 7), Store(Path(tmp) / 'db'), None), voice=None)
            runner._handler = AsyncMock(return_value=None)
            with patch('app.telegram.runner.time', side_effect=[1000.5, 1012.5]), \
                    patch.object(latency, 'monotonic_ns', return_value=123), \
                    self.assertLogs('app.latency', 'INFO') as logs, self.assertRaises(asyncio.CancelledError):
                await runner.poll()
        rows = [json.loads(r.getMessage().removeprefix('LIFEOS_LATENCY ')) for r in logs.records]
        self.assertEqual([r['pre_poll_age_ms'] for r in rows], [500, 10500, 7500])
        self.assertEqual([(r['total_ms'], r['queue_ms']) for r in rows], [(0, 0)] * 3)

    async def test_store_time_is_not_queue(self):
        clock = [10]

        def begin(*args, **kwargs):
            clock[0] += 100
            return 'pending', None, False

        store = SimpleNamespace(begin=begin, finish=lambda key: None)
        ingress = Ingress(OwnerIdentity(7, 7), store, None)
        with patch.object(latency, 'monotonic_ns', side_effect=lambda: clock[0]), latency.capture(0) as timing:
            await ingress.handle(Update(1, 7, 7, 'private'))
        self.assertEqual(timing.totals['queue'], 10)

    async def test_handled_errors_do_not_count_as_success(self):
        menu = Menu(AsyncMock(), AsyncMock())
        session = SimpleNamespace(backend=SimpleNamespace(read=AsyncMock(return_value=httpx.Response(500))))
        session.backend.assistant = AsyncMock(return_value=httpx.Response(200, json={'status': 'answer'}))
        for action in (lambda: menu.text('/tasks', session), lambda: menu._buttons(session, 'x' * 4000, []),
                       lambda: menu._preview(session, [{}]), lambda: menu.assistant('test', session)):
            with latency.capture(0) as timing:
                await action()
            self.assertEqual(timing.outcome, 'error')

    async def test_timeout_keeps_retry_contract(self):
        with latency.capture(0) as timing, self.assertRaises(TelegramTransient):
            await telegram_call(AsyncMock(side_effect=TimeoutError))
        self.assertEqual(timing.outcome, 'timeout')

    async def test_failed_file_delivery_and_render_boundaries(self):
        types = SimpleNamespace(BufferedInputFile=object, InlineKeyboardButton=object, InlineKeyboardMarkup=object,
                                KeyboardButton=object, ReplyKeyboardMarkup=object, LinkPreviewOptions=lambda **kw: kw)
        self.enterContext(patch.dict('sys.modules', {'aiogram.types': types}))
        runner = TelegramRunner(SimpleNamespace(id=33), None, voice=None)
        with patch('app.telegram.runner.telegram_call', new=AsyncMock(return_value=None)), \
                latency.capture(0) as timing:
            await runner.send_file(7, 'test.txt', b'fixture')
            self.assertEqual(timing.outcome, 'error')
        clock = [0]

        def limit(text):
            clock[0] += 20
            return text

        with patch('app.telegram.runner.telegram_call', new=AsyncMock(return_value=SimpleNamespace(message_id=3))), \
                patch('app.telegram.runner.limit_text', side_effect=limit), \
                patch.object(latency, 'monotonic_ns', side_effect=lambda: clock[0]), latency.capture(0) as timing:
            await runner.send(7, 'test')
        self.assertEqual(timing.totals['render'], 20)

    def test_batch_wait_and_nested_spans(self):
        with latency.capture(0) as timing:
            with patch.object(latency, 'monotonic_ns', side_effect=[
                n * 1_000_000 for n in (20, 20, 30, 70, 80, 80, 90)
            ]):
                latency.admit(latency.monotonic_ns())
                with latency.span('api'):
                    with latency.span('llm'):
                        pass
                with latency.span('send'):
                    pass
        row = timing.summary(100_000_000)
        self.assertEqual((row['total_ms'], row['queue_ms'], row['other_ms']), (100, 20, 10))
        self.assertEqual((row['api_ms'], row['llm_ms'], row['send_ms']), (60, 40, 10))

    def test_context_reset_after_error(self):
        with self.assertRaises(ValueError), latency.capture(0), latency.span('api'):
            raise ValueError('SECRET_CANARY')
        with latency.capture(0) as timing:
            latency.mark('SECRET_CANARY')
            latency.record('SECRET_CANARY', 50)
        self.assertEqual(timing.summary(1)['api_count'], 0)
        self.assertNotIn('SECRET_CANARY', str(timing.summary(1)))

    async def test_private_attempt_only(self):
        def event(uid, sender=7):
            message = SimpleNamespace(from_user=SimpleNamespace(id=sender), chat=SimpleNamespace(id=7, type='private'),
                                      message_id=uid, text='SECRET_CANARY', voice=None)
            return SimpleNamespace(update_id=uid, message=message, callback_query=None)

        unsupported = SimpleNamespace(update_id=0, message=None, callback_query=None)
        batch = [unsupported, event(1, 8), event(2), event(2), event(3)]
        bot = SimpleNamespace(id=33, get_updates=AsyncMock(side_effect=[batch, asyncio.CancelledError]))
        with TemporaryDirectory() as tmp:
            runner = TelegramRunner(bot, Ingress(OwnerIdentity(7, 7), Store(Path(tmp) / 'db'), None), voice=None)
            runner._handler = AsyncMock(return_value=None)
            with self.assertLogs('app.latency', 'INFO') as logs, self.assertRaises(asyncio.CancelledError):
                await runner.poll()
        self.assertEqual(len(logs.records), 2)
        self.assertNotIn('SECRET_CANARY', str(logs.output))
        rows = [json.loads(r.getMessage().removeprefix('LIFEOS_LATENCY ')) for r in logs.records]
        self.assertEqual(rows[0]['kind'], 'text')
        self.assertGreaterEqual(rows[1]['queue_ms'], rows[0]['total_ms'])
