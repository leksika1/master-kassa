import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, Message, Voice

from master_kassa.rules.consent import HumanAction
from master_kassa.services.orders import FlowError
from master_kassa.stt import SpeechToText, TranscriptionError

MAX_VOICE_SECONDS = 240
MAX_VOICE_BYTES = 19_000_000
VOICE_DOWNLOAD_TIMEOUT_SECONDS = 15


def action_of(callback: CallbackQuery, text: str) -> HumanAction:
    return HumanAction(callback.from_user.id, callback.message.message_id, f"cb:{callback.id}", text)


def message_action(message: Message, text: str) -> HumanAction:
    return HumanAction(message.from_user.id, message.message_id, f"msg:{message.message_id}", text)


async def transcribe_voice(bot: Bot, voice: Voice, stt: SpeechToText, *, too_large: str) -> str:
    if voice.duration > MAX_VOICE_SECONDS or (voice.file_size or 0) > MAX_VOICE_BYTES:
        raise FlowError(too_large)
    with TemporaryDirectory(prefix="master-kassa-voice-") as directory:
        audio = Path(directory) / "voice.ogg"
        try:
            async with asyncio.timeout(VOICE_DOWNLOAD_TIMEOUT_SECONDS):
                await bot.download(voice, destination=audio)
            size = audio.stat().st_size
        except (TimeoutError, TelegramAPIError, OSError):
            raise TranscriptionError("Не удалось скачать запись. Повторите попытку или пришлите текст.") from None
        if size > MAX_VOICE_BYTES:
            raise FlowError(too_large)
        return await stt.transcribe(audio)


async def send_long(message: Message, text: str, **last_kwargs):
    lines = text.splitlines()
    parts = []
    current = ""
    for line in lines:
        while len(line) > 3700:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:3700])
            line = line[3700:]
        if len(current) + len(line) + 1 > 3700:
            parts.append(current)
            current = ""
        current += ("\n" if current else "") + line
    for part in parts:
        await message.answer(part)
    if current:
        await message.answer(current, **last_kwargs)
