import asyncio
import logging
import os
import sys
import wave
from pathlib import Path
from threading import Event
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.types import Voice

from master_kassa.bot.voice import transcribe_voice
from master_kassa.config import Settings
from master_kassa.services.orders import FlowError
from master_kassa.stt import LocalWhisper, TranscriptionError


@pytest.fixture
def model_factory(monkeypatch):
    factory = Mock()
    monkeypatch.setitem(sys.modules, "faster_whisper", SimpleNamespace(WhisperModel=factory))
    return factory


@pytest.fixture
def audio(tmp_path):
    file = tmp_path / "message.ogg"
    file.write_bytes(b"sample")
    return file


async def test_background_warmup_and_recognition(model_factory, audio, caplog):
    loading, release = Event(), Event()
    model = model_factory.return_value

    def load(*args, **kwargs):
        loading.set()
        assert release.wait(5)
        return model

    def recognize(stream, **kwargs):
        assert stream.read() == b"sample"
        return iter([SimpleNamespace(text=" Замените масло. ")]), None

    model_factory.side_effect = load
    model.transcribe.side_effect = recognize
    stt = LocalWhisper(cpu_threads=3)
    caplog.set_level(logging.INFO, logger="master_kassa.stt")
    startup = asyncio.create_task(stt.warm_up())
    try:
        assert await asyncio.to_thread(loading.wait, 5)
        with pytest.raises(TranscriptionError, match="пришлите текст"):
            await stt.transcribe(audio)
    finally:
        release.set()
        await startup

    assert await stt.transcribe(audio) == "Замените масло."
    model_factory.assert_called_once_with("large-v3-turbo", device="cpu", compute_type="int8", cpu_threads=3)
    assert model.transcribe.call_args.kwargs == {"language": "ru", "vad_filter": True, "beam_size": 1, "best_of": 1}
    assert "stt_model_loaded" in caplog.text and "stt_transcription_seconds=" in caplog.text
    assert "Замените масло" not in caplog.text


@pytest.mark.parametrize("phase", ["load", "recognition"])
async def test_whisper_failure_offers_text_without_logging_exception_content(model_factory, audio, caplog, phase):
    failing = model_factory if phase == "load" else model_factory.return_value.transcribe
    failing.side_effect = RuntimeError("private transcript")
    stt = LocalWhisper()
    await stt.warm_up()
    with pytest.raises(TranscriptionError, match="пришлите текст"):
        await stt.transcribe(audio)
    assert "error_type=RuntimeError" in caplog.text
    assert "private transcript" not in caplog.text


async def test_timeout_keeps_transcription_slot_until_worker_finishes(model_factory, audio):
    started, release = Event(), Event()

    def recognize(stream, **kwargs):
        started.set()
        assert release.wait(5)
        assert stream.read() == b"sample"
        return iter([SimpleNamespace(text="Масло")]), None

    model = model_factory.return_value
    model.transcribe.side_effect = recognize
    stt = LocalWhisper(timeout_seconds=0.2)
    await stt.warm_up()
    try:
        with pytest.raises(TranscriptionError, match="пришлите текст"):
            await stt.transcribe(audio)
        assert started.is_set()
        with pytest.raises(TranscriptionError, match="пришлите текст"):
            await stt.transcribe(audio)
        model.transcribe.assert_called_once()
        audio.unlink()
    finally:
        job = stt._job
        release.set()
        if job is not None:
            assert await asyncio.wait_for(asyncio.shield(job), 5) == "Масло"

    audio.write_bytes(b"sample")
    assert await stt.transcribe(audio) == "Масло"
    assert model.transcribe.call_count == 2


def test_local_stt_env_overrides(monkeypatch):
    monkeypatch.setenv("STT_CPU_THREADS", "2")
    monkeypatch.setenv("STT_TIMEOUT_SECONDS", "12.5")
    monkeypatch.setenv("STT_MODEL", "small")
    settings = Settings(_env_file=None)
    assert (settings.stt_model, settings.stt_cpu_threads, settings.stt_timeout_seconds) == ("small", 2, 12.5)


@pytest.mark.parametrize(("duration", "reported_size", "download_attempts"), [(241, None, 0), (10, 9, 0), (10, None, 1)])
async def test_voice_limits_prevent_transcription(monkeypatch, duration, reported_size, download_attempts):
    monkeypatch.setattr("master_kassa.bot.voice.MAX_VOICE_BYTES", 8)

    async def download(voice, *, destination, seek):
        destination.write(b"12345678")
        destination.write(b"9")

    bot = SimpleNamespace(download=AsyncMock(side_effect=download))
    stt = SimpleNamespace(transcribe=AsyncMock())
    voice = Voice(file_id="voice", file_unique_id="voice", duration=duration, file_size=reported_size)
    with pytest.raises(FlowError, match="19 МБ"):
        await transcribe_voice(bot, voice, stt)
    assert bot.download.await_count == download_attempts
    stt.transcribe.assert_not_awaited()


async def test_voice_download_timeout_offers_text_and_cleans_temp_file(monkeypatch):
    monkeypatch.setattr("master_kassa.bot.voice.VOICE_DOWNLOAD_TIMEOUT_SECONDS", 0.01)
    partial = []

    async def download(voice, *, destination, seek):
        partial.append(Path(destination.raw.name))
        destination.write(b"partial")
        await asyncio.Event().wait()

    bot = SimpleNamespace(download=download)
    stt = SimpleNamespace(transcribe=AsyncMock())
    voice = Voice(file_id="voice", file_unique_id="voice", duration=10)
    with pytest.raises(TranscriptionError, match="пришлите текст"):
        await transcribe_voice(bot, voice, stt)
    assert len(partial) == 1 and not partial[0].exists()
    stt.transcribe.assert_not_awaited()


@pytest.mark.slow
@pytest.mark.skipif(os.getenv("RUN_REAL_STT") != "1", reason="set RUN_REAL_STT=1 to download and run Whisper")
async def test_real_whisper():
    audio = Path(__file__).with_name("fixtures") / "stt_ru.wav"
    with wave.open(str(audio), "rb") as sample:
        duration = sample.getnframes() / sample.getframerate()
    settings = Settings(_env_file=None)
    stt = LocalWhisper(
        settings.stt_model or "large-v3-turbo", settings.stt_device, settings.stt_compute_type,
        cpu_threads=settings.stt_cpu_threads, timeout_seconds=settings.stt_timeout_seconds,
    )
    started = perf_counter()
    await stt.warm_up()
    load_time = perf_counter() - started
    started = perf_counter()
    transcript = await stt.transcribe(audio)
    print(f"{stt.model_id} ({stt.cpu_threads} threads): audio={duration:.2f}s "
          f"load={load_time:.2f}s transcription={perf_counter() - started:.2f}s\n{transcript}")
    normalized = transcript.lower()
    # Check the spoken work items while allowing minor transcription errors across models.
    assert all(stem in normalized for stem in ("масл", "фильт", "колод", "схожд"))
