import asyncio
from io import BufferedWriter
from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import Voice

from master_kassa.services.orders import FlowError
from master_kassa.stt import SpeechToText, TranscriptionError

MAX_VOICE_BYTES = 19_000_000
MAX_VOICE_SECONDS = 240
VOICE_DOWNLOAD_TIMEOUT_SECONDS = 15
VOICE_LIMIT_MESSAGE = "Пришлите запись до 4 минут и 19 МБ или отправьте текст."


class VoiceFile(BufferedWriter):
    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > MAX_VOICE_BYTES:
            raise FlowError(VOICE_LIMIT_MESSAGE)
        return super().write(data)


async def transcribe_voice(bot: Bot, voice: Voice, stt: SpeechToText) -> str:
    if voice.duration > MAX_VOICE_SECONDS or (voice.file_size or 0) > MAX_VOICE_BYTES:
        raise FlowError(VOICE_LIMIT_MESSAGE)
    with TemporaryDirectory(prefix="master-kassa-voice-") as folder:
        path = Path(folder) / "voice.ogg"
        try:
            with VoiceFile(path.open("wb", buffering=0)) as destination:
                async with asyncio.timeout(VOICE_DOWNLOAD_TIMEOUT_SECONDS):
                    await bot.download(voice, destination=destination, seek=False)
        except (TimeoutError, TelegramAPIError, OSError):
            raise TranscriptionError("Не удалось скачать запись. Повторите попытку или пришлите текст.") from None
        return await stt.transcribe(path)
