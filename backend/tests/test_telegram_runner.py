import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from app.telegram.client import BackendUnavailable
from app.telegram.ingress import Ingress, OwnerIdentity
from app.telegram.runner import TelegramRunner, TelegramTransient, update_envelope
from app.telegram.state import Store
from app.telegram.voice import VoiceProcessor


def message(*, sender=7, chat=7, kind='private', message_id=3):
    return SimpleNamespace(from_user=SimpleNamespace(id=sender), chat=SimpleNamespace(id=chat, type=kind),
                           message_id=message_id, date=1, text='Привет', voice=None)


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    def test_callback_identity_uses_callback_actor_and_accessible_bot_message(self):
        raw = SimpleNamespace(update_id=22, message=None, callback_query=SimpleNamespace(
            data='opaque', from_user=SimpleNamespace(id=7), message=message(sender=33), id='cb',
        ))
        envelope = update_envelope(raw, bot_id=33)
        self.assertEqual((envelope.user_id, envelope.chat_id, envelope.message_id), (7, 7, 3))
        self.assertTrue(envelope.callback_query and envelope.callback_bot_message)
        raw.callback_query.message = SimpleNamespace(message_id=3, chat=message().chat, date=0)
        self.assertFalse(update_envelope(raw, bot_id=33).callback_bot_message)
        raw.callback_query.message = message(sender=7)
        self.assertFalse(update_envelope(raw, bot_id=33).callback_bot_message)

    async def test_untrusted_message_or_callback_never_gets_remote_reply(self):
        bot = SimpleNamespace(id=33, send_message=AsyncMock(), answer_callback_query=AsyncMock())
        ingress = SimpleNamespace(handle=AsyncMock(return_value=SimpleNamespace(status='unauthorized')))
        runner = TelegramRunner(bot, ingress, voice=None)
        raw = SimpleNamespace(update_id=1, message=message(sender=8), callback_query=None)
        await runner.handle(raw)
        raw.message = None
        raw.callback_query = SimpleNamespace(data='fake', from_user=SimpleNamespace(id=8), message=message(sender=33))
        await runner.handle(raw)
        bot.send_message.assert_not_awaited()
        bot.answer_callback_query.assert_not_awaited()

    async def test_uncertain_update_instructs_owner_to_check_result(self):
        runner = TelegramRunner(SimpleNamespace(id=33), SimpleNamespace(
            handle=AsyncMock(return_value=SimpleNamespace(status='uncertain', value=None)),
        ), voice=None)
        runner.send = AsyncMock(return_value=4)
        raw = SimpleNamespace(update_id=1, message=message(), callback_query=None)
        await runner.handle(raw)
        self.assertIn('Проверьте', runner.send.await_args.args[1])

    async def test_empty_successful_poll_clears_acknowledged_offset(self):
        bot = SimpleNamespace(id=33, get_updates=AsyncMock(side_effect=[
            [SimpleNamespace(update_id=8)], [], asyncio.CancelledError,
        ]))
        runner = TelegramRunner(bot, None, voice=None)
        runner.handle = AsyncMock()
        with self.assertRaises(asyncio.CancelledError):
            await runner.poll()
        self.assertEqual([call.kwargs['offset'] for call in bot.get_updates.await_args_list], [None, 9, None])

    async def test_transient_update_does_not_advance_the_poll_offset(self):
        update = SimpleNamespace(update_id=8)
        bot = SimpleNamespace(id=33, get_updates=AsyncMock(side_effect=[[update], [update], asyncio.CancelledError]))
        runner = TelegramRunner(bot, None, voice=None)
        runner.handle = AsyncMock(side_effect=[BackendUnavailable(), None])
        with patch('app.telegram.runner.asyncio.sleep', new_callable=AsyncMock) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                await runner.poll()
        sleep.assert_awaited_once_with(1)
        self.assertEqual([call.kwargs['offset'] for call in bot.get_updates.await_args_list], [None, None, 9])

    async def test_repeated_telegram_failure_does_not_block_the_next_update(self):
        failing, later = SimpleNamespace(update_id=8), SimpleNamespace(update_id=9)
        batch = [failing, later]
        bot = SimpleNamespace(id=33, get_updates=AsyncMock(side_effect=[batch, batch, batch, asyncio.CancelledError]))
        runner = TelegramRunner(bot, None, voice=None)
        runner.handle = AsyncMock(side_effect=[TelegramTransient(), TelegramTransient(), TelegramTransient(), None])
        with patch('app.telegram.runner.asyncio.sleep', new_callable=AsyncMock):
            with self.assertRaises(asyncio.CancelledError):
                await runner.poll()
        self.assertEqual(runner.handle.await_args.args, (later,))
        self.assertEqual(bot.get_updates.await_args.kwargs['offset'], 10)

    async def test_backend_outage_still_allows_later_local_delivery_toggle(self):
        failing, later = message(), message(message_id=4)
        failing.text, later.text = '/add SQL', '/notify off'
        batch = [SimpleNamespace(update_id=index, message=msg, callback_query=None)
                 for index, msg in enumerate((failing, later), 8)]
        bot = SimpleNamespace(id=33, get_updates=AsyncMock(side_effect=[batch, batch, batch, asyncio.CancelledError]))
        backend = SimpleNamespace(apply=AsyncMock(side_effect=BackendUnavailable()))
        with TemporaryDirectory() as work:
            state = Store(Path(work) / 'adapter.sqlite3')
            state.set_enabled(True)
            runner = TelegramRunner(bot, Ingress(OwnerIdentity(7, 7), state, backend), voice=None, delivery=state)
            runner.send = AsyncMock(return_value=6)
            with patch('app.telegram.runner.asyncio.sleep', new_callable=AsyncMock):
                with self.assertRaises(asyncio.CancelledError):
                    await runner.poll()
            self.assertFalse(state.enabled())
        self.assertEqual(backend.apply.await_count, 3)
        self.assertIn('Проверьте', runner.send.await_args_list[0].args[1])
        self.assertEqual(bot.get_updates.await_args.kwargs['offset'], 10)

    async def test_delivery_waits_for_a_successful_poll(self):
        runner = TelegramRunner(SimpleNamespace(id=33), None, voice=None)
        checked = asyncio.Event()

        async def deliver_one():
            checked.set()
            return False

        task = asyncio.create_task(runner.deliver(SimpleNamespace(deliver_one=deliver_one)))
        try:
            await asyncio.sleep(0)
            self.assertFalse(checked.is_set())
            runner._poll_ready.set()
            await asyncio.wait_for(checked.wait(), timeout=1)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

    async def test_voice_uses_mock_telegram_download_and_text_assistant(self):
        model = AsyncMock(return_value=httpx.Response(200, json={'status': 'answer', 'answer': 'Ответ'}))
        session = SimpleNamespace(backend=SimpleNamespace(assistant=model), execute=AsyncMock())
        mock_voice = AsyncMock(return_value='Запиши, что я учил SQL')

        async def route(envelope, handler):
            self.assertEqual((envelope.chat_id, envelope.user_id), (7, 7))
            await handler(session)
            return SimpleNamespace(status='handled', value=None)

        async def download(_, *, destination, seek, timeout):
            self.assertFalse(seek)
            destination.write(b'fake-ogg')
            destination.flush()

        bot = SimpleNamespace(id=33, get_file=AsyncMock(return_value=SimpleNamespace(file_path='file.ogg')),
                              download_file=AsyncMock(side_effect=download))
        runner = TelegramRunner(bot, SimpleNamespace(handle=route), voice=VoiceProcessor(mock_voice))
        runner.send = AsyncMock(return_value=11)
        incoming = message()
        incoming.text = None
        incoming.voice = SimpleNamespace(duration=4, file_size=8, file_id='fixture')
        await runner.handle(SimpleNamespace(update_id=44, message=incoming, callback_query=None))
        model.assert_awaited_once_with('Запиши, что я учил SQL', mode='auto')
        session.execute.assert_not_awaited()
        runner.send.assert_awaited_once_with(7, 'Распознано: «Запиши, что я учил SQL»\n\nОтвет')
        self.assertFalse(mock_voice.await_args.args[0].exists())
