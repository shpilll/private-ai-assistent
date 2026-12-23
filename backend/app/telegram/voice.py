"""Bounded voice input shared by local and mock transcription providers."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Protocol

from app import latency


MAX_BYTES = 2 * 1024 * 1024
MAX_SECONDS = 90
MAX_TRANSCRIPT = 4_000


class VoiceError(Exception):
    """A stable, content-free reason the bot can translate for the owner."""


@dataclass(frozen=True, slots=True)
class VoiceInput:
    duration: int
    size: int | None


class Transcriber(Protocol):
    def __call__(self, path: Path, *, max_seconds: int) -> Awaitable[str]: ...


class _BoundedDownload:
    def __init__(self, file: BinaryIO):
        self.file = file
        self.received = 0

    def write(self, data: bytes) -> int:
        self.received += len(data)
        if self.received > MAX_BYTES:
            raise VoiceError('limit')
        return self.file.write(data)

    def flush(self) -> None:
        self.file.flush()


class VoiceProcessor:
    def __init__(self, transcribe: Transcriber | None, *, download_timeout: float = 25,
                 transcribe_timeout: float = 90):
        self.transcribe = transcribe
        self.download_timeout = download_timeout
        self.transcribe_timeout = transcribe_timeout
        self._active = False

    async def process(self, voice: VoiceInput, download: Callable[[_BoundedDownload], Awaitable[None]]) -> str:
        try:
            return await self._process(voice, download)
        except VoiceError as error:
            latency.mark('timeout' if str(error) == 'timeout' else 'error')
            raise

    async def _process(self, voice: VoiceInput, download: Callable[[_BoundedDownload], Awaitable[None]]) -> str:
        if self.transcribe is None:
            raise VoiceError('disabled')
        if not 1 <= voice.duration <= MAX_SECONDS or (voice.size is not None and not 1 <= voice.size <= MAX_BYTES):
            raise VoiceError('limit')
        if self._active:
            raise VoiceError('busy')
        self._active = True
        try:
            with TemporaryDirectory(prefix='lifeos-voice-') as scratch:
                path = Path(scratch) / 'voice.ogg'
                with path.open('wb') as file:
                    sink = _BoundedDownload(file)
                    async with asyncio.timeout(self.download_timeout):
                        with latency.span('download'):
                            await download(sink)
                if sink.received == 0:
                    raise VoiceError('empty')
                async with asyncio.timeout(self.transcribe_timeout):
                    with latency.span('stt'):
                        text = (await self.transcribe(path, max_seconds=MAX_SECONDS)).strip()
                if not text:
                    raise VoiceError('empty')
                if len(text) > MAX_TRANSCRIPT:
                    raise VoiceError('limit')
                return text
        except TimeoutError:
            raise VoiceError('timeout') from None
        except VoiceError:
            raise
        except Exception:
            raise VoiceError('unavailable') from None
        finally:
            self._active = False
