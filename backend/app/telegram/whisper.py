"""Local multilingual Whisper in a subprocess so inference can be cancelled."""

import asyncio
from contextlib import suppress
import os
from pathlib import Path
import sys

from app.telegram.voice import MAX_SECONDS, MAX_TRANSCRIPT, VoiceError


SAMPLE_RATE = 16_000
_CREDENTIALS = {'TELEGRAM_BOT_TOKEN', 'LIFEOS_OWNER_TOKEN', 'OPENROUTER_API_KEY', 'POSTGRES_PASSWORD'}


class WhisperProvider:
    def __init__(self, model: Path):
        self.model = model

    async def __call__(self, path: Path, *, max_seconds: int) -> str:
        env = {key: value for key, value in os.environ.items() if key.upper() not in _CREDENTIALS}
        process = await asyncio.create_subprocess_exec(
            sys.executable, '-m', 'app.telegram.whisper', str(self.model), str(path), str(max_seconds),
            env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            stdout, _ = await process.communicate()
        except asyncio.CancelledError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
            raise
        if process.returncode == 2:
            raise VoiceError('limit')
        if process.returncode != 0:
            raise VoiceError('unavailable')
        return stdout.decode('utf-8')


def _decode(path: Path, max_seconds: int):
    import av
    import numpy as np

    chunks = []
    samples = 0
    with av.open(str(path), format='ogg') as source:
        if len(source.streams.audio) != 1 or source.streams.audio[0].codec_context.name != 'opus':
            raise VoiceError('unavailable')
        resampler = av.AudioResampler(format='s16', layout='mono', rate=SAMPLE_RATE)

        def append(frames):
            nonlocal samples
            for frame in frames:
                samples += frame.samples
                if samples > max_seconds * SAMPLE_RATE:
                    raise VoiceError('limit')
                chunks.append(frame.to_ndarray().reshape(-1))

        for frame in source.decode(audio=0):
            append(resampler.resample(frame))
        append(resampler.resample(None))
    if not chunks:
        raise VoiceError('empty')
    return np.concatenate(chunks).astype(np.float32) / 32_768.0


def _transcribe(model_path: Path, audio_path: Path, max_seconds: int) -> str:
    from faster_whisper import WhisperModel

    if not model_path.is_dir():
        raise VoiceError('unavailable')
    samples = _decode(audio_path, max_seconds)
    model = WhisperModel(str(model_path), device='cpu', compute_type='int8', cpu_threads=2, local_files_only=True)
    segments, _ = model.transcribe(samples, language='ru', beam_size=1, without_timestamps=True, vad_filter=True)
    text = ''
    for segment in segments:
        text += segment.text
        if len(text) > MAX_TRANSCRIPT:
            raise VoiceError('limit')
    return text


def main() -> int:
    try:
        model, audio, limit = sys.argv[1:]
        seconds = int(limit)
        if not 1 <= seconds <= MAX_SECONDS:
            return 2
        result = _transcribe(Path(model), Path(audio), seconds)
        sys.stdout.buffer.write(result.encode('utf-8'))
    except VoiceError as error:
        return 2 if str(error) == 'limit' else 1
    except Exception:
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
