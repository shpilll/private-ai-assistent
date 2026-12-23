import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from app import latency
from app.telegram.ingress import Ingress, OwnerIdentity
from app.telegram.runner import TelegramRunner
from app.telegram.state import Store


class LatencyTests(unittest.IsolatedAsyncioTestCase):
    def test_batch_wait_and_nested_spans(self):
        with latency.capture(0) as timing:
            with patch.object(latency, 'monotonic_ns', side_effect=[
                n * 1_000_000 for n in (20, 20, 30, 70, 80, 80, 90)
            ]):
                latency.admit()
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

        batch = [event(1, 8), event(2), event(2), event(3)]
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
