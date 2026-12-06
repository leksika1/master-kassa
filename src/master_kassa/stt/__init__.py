import asyncio
import logging
from concurrent.futures import Future
from io import BytesIO
from pathlib import Path
from threading import Thread
from time import perf_counter
from typing import Protocol

from openai import AsyncOpenAI, OpenAIError
from pydantic import SecretStr

from master_kassa.config import available_cpu_count
from master_kassa.http import openai_http_client

logger = logging.getLogger(__name__)
LOCAL_FALLBACK = "Локальное распознавание недоступно. Проверьте модель или пришлите текст."


class TranscriptionError(ValueError):
    pass


class SpeechToText(Protocol):
    async def transcribe(self, audio: Path) -> str: ...


class LocalWhisper:
    def __init__(self, model: str = "large-v3-turbo", device: str = "cpu", compute_type: str = "int8", *,
                 cpu_threads: int | None = None, timeout_seconds: float = 30):
        self.model_id, self.device, self.compute_type = model, device, compute_type
        self.cpu_threads = available_cpu_count() if cpu_threads is None else cpu_threads
        self.timeout_seconds = timeout_seconds
        self._model = None
        self._job: asyncio.Task[str | None] | None = None

    def _load_model(self):
        from faster_whisper import WhisperModel

        return WhisperModel(
            self.model_id, device=self.device, compute_type=self.compute_type, cpu_threads=self.cpu_threads,
        )

    async def warm_up(self) -> None:
        started = perf_counter()
        loaded = Future()

        def load():
            try:
                model = self._load_model()
            except Exception as exc:
                loaded.set_exception(exc)
            else:
                loaded.set_result(model)

        # Native model loading can outlive shutdown. Keep it out of asyncio's joined executor.
        loaded.set_running_or_notify_cancel()
        Thread(target=load, name="whisper-model-loader", daemon=True).start()
        try:
            self._model = await asyncio.wrap_future(loaded)
        except Exception as exc:
            logger.warning("stt_model_load_failed seconds=%.2f error_type=%s",
                           perf_counter() - started, type(exc).__name__)
        else:
            logger.info("stt_model_loaded model=%s device=%s cpu_threads=%d seconds=%.2f",
                        self.model_id, self.device, self.cpu_threads, perf_counter() - started)

    def _recognize(self, audio: bytes) -> str:
        segments, _ = self._model.transcribe(
            BytesIO(audio), language="ru", vad_filter=True, beam_size=1, best_of=1,
        )
        return " ".join(segment.text.strip() for segment in segments)

    async def _transcribe(self, audio: bytes) -> str | None:
        started = perf_counter()
        try:
            return await asyncio.to_thread(self._recognize, audio)
        except Exception as exc:
            logger.warning("stt_transcription_failed error_type=%s", type(exc).__name__)
            return None
        finally:
            self._job = None
            logger.info("stt_transcription_seconds=%.2f", perf_counter() - started)

    async def transcribe(self, audio: Path) -> str:
        if self._model is None or self._job is not None:
            raise TranscriptionError(LOCAL_FALLBACK)
        # The worker owns the audio after the request times out and removes its temporary file.
        try:
            payload = audio.read_bytes()
        except OSError:
            raise TranscriptionError(LOCAL_FALLBACK) from None
        self._job = asyncio.create_task(self._transcribe(payload))
        try:
            transcript = await asyncio.wait_for(asyncio.shield(self._job), self.timeout_seconds)
        except TimeoutError:
            logger.warning("stt_transcription_timeout seconds=%.2f", self.timeout_seconds)
            raise TranscriptionError(LOCAL_FALLBACK) from None
        if not transcript:
            raise TranscriptionError(LOCAL_FALLBACK)
        return transcript


class ApiTranscriber:
    def __init__(self, key: SecretStr, base_url: str | None, model: str, *, proxy: SecretStr | None = None):
        self._client = AsyncOpenAI(
            api_key=key.get_secret_value(), base_url=base_url, timeout=60,
            http_client=openai_http_client(proxy),
        )
        self.model = model

    async def close(self):
        await self._client.close()

    async def transcribe(self, audio: Path) -> str:
        try:
            with audio.open("rb") as source:
                result = await self._client.audio.transcriptions.create(
                    file=source, model=self.model, language="ru",
                )
            return result.text
        except (OpenAIError, OSError):
            raise TranscriptionError(
                "Сервис распознавания недоступен. Повторите попытку или пришлите текст."
            ) from None
