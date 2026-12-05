import asyncio
from pathlib import Path
from typing import Protocol

from openai import AsyncOpenAI, OpenAIError
from pydantic import SecretStr

from master_kassa.http import openai_http_client


class TranscriptionError(ValueError):
    pass


class SpeechToText(Protocol):
    async def transcribe(self, audio: Path) -> str: ...


class LocalWhisper:
    def __init__(self, model: str = "large-v3-turbo", device: str = "cpu", compute_type: str = "default"):
        self.model_id, self.device, self.compute_type = model, device, compute_type
        self._model = None
        self._lock = asyncio.Lock()

    def _transcribe(self, audio: Path) -> str:
        from faster_whisper import WhisperModel

        if self._model is None:
            self._model = WhisperModel(self.model_id, device=self.device, compute_type=self.compute_type)
        segments, _ = self._model.transcribe(str(audio), language="ru", vad_filter=True)
        return " ".join(segment.text.strip() for segment in segments)

    async def transcribe(self, audio: Path) -> str:
        async with self._lock:
            try:
                return await asyncio.to_thread(self._transcribe, audio)
            except Exception:
                raise TranscriptionError(
                    "Локальное распознавание недоступно. Проверьте модель или пришлите текст."
                ) from None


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
