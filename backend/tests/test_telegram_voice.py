import asyncio
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, Mock, patch

from app.telegram.voice import VoiceError, VoiceInput, VoiceProcessor


class VoiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_transcribes_russian_and_removes_temporary_file(self):
        paths = []

        async def transcribe(path, *, max_seconds):
            paths.append(path)
            self.assertEqual(path.read_bytes(), b'voice-fixture')
            self.assertEqual(max_seconds, 90)
            return ' Сегодня я изучал SQL. '

        async def download(target):
            target.write(b'voice-fixture')
            target.flush()

        text = await VoiceProcessor(transcribe).process(VoiceInput(5, 13), download)
        self.assertEqual(text, 'Сегодня я изучал SQL.')
        self.assertFalse(paths[0].exists())
        self.assertFalse(paths[0].parent.exists())

    async def test_rejects_metadata_and_actual_bytes_before_provider(self):
        calls = []

        async def transcribe(path, *, max_seconds):
            calls.append(path)

        async def download(target):
            calls.append('download')
            target.write(b'a' * (2 * 1024 * 1024))
            target.write(b'b')

        processor = VoiceProcessor(transcribe)
        for voice in (VoiceInput(91, 4), VoiceInput(4, 2 * 1024 * 1024 + 1), VoiceInput(0, None)):
            with self.assertRaisesRegex(VoiceError, 'limit'):
                await processor.process(voice, download)
        self.assertEqual(calls, [])
        with self.assertRaisesRegex(VoiceError, 'limit'):
            await processor.process(VoiceInput(4, None), download)
        self.assertEqual(calls, ['download'])

    async def test_timeout_removes_file_and_releases_capacity(self):
        paths = []

        async def transcribe(path, *, max_seconds):
            paths.append(path)
            await asyncio.Event().wait()

        async def download(target):
            target.write(b'fixture')

        processor = VoiceProcessor(transcribe, transcribe_timeout=0.01)
        for _ in range(2):
            with self.assertRaisesRegex(VoiceError, 'timeout'):
                await processor.process(VoiceInput(2, 7), download)
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(not path.exists() for path in paths))

    async def test_concurrent_voice_and_disabled_provider_never_download(self):
        started = asyncio.Event()
        finish = asyncio.Event()
        calls = []

        async def transcribe(path: Path, *, max_seconds):
            started.set()
            await finish.wait()
            return 'Привет'

        async def download(target):
            calls.append(1)
            target.write(b'voice')

        voice = VoiceInput(1, 5)
        with self.assertRaisesRegex(VoiceError, 'disabled'):
            await VoiceProcessor(None).process(voice, download)
        processor = VoiceProcessor(transcribe)
        first = asyncio.create_task(processor.process(voice, download))
        await started.wait()
        try:
            with self.assertRaisesRegex(VoiceError, 'busy'):
                await processor.process(voice, download)
            self.assertEqual(calls, [1])
        finally:
            finish.set()
            self.assertEqual(await first, 'Привет')

    async def test_whisper_provider_cancels_worker_and_does_not_inherit_bot_credentials(self):
        from app.telegram.whisper import WhisperProvider

        child = Mock(returncode=None, wait=AsyncMock())

        async def communicate():
            await asyncio.Event().wait()

        child.communicate = communicate
        provider = WhisperProvider(Path('local-model'))
        with patch.dict('os.environ', {'TELEGRAM_BOT_TOKEN': 'synthetic', 'LIFEOS_OWNER_TOKEN': 'synthetic'}), \
             patch('asyncio.create_subprocess_exec', new_callable=AsyncMock, return_value=child) as launch:
            with self.assertRaises(TimeoutError):
                async with asyncio.timeout(0.01):
                    await provider(Path('input.ogg'), max_seconds=90)
        child.kill.assert_called_once()
        child.wait.assert_awaited_once()
        self.assertNotIn('TELEGRAM_BOT_TOKEN', launch.await_args.kwargs['env'])
        self.assertNotIn('LIFEOS_OWNER_TOKEN', launch.await_args.kwargs['env'])
