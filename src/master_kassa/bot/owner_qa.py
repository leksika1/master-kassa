from pathlib import Path
from tempfile import TemporaryDirectory

from aiogram import Bot, F, Router
from aiogram.filters import Command, Filter, StateFilter
from aiogram.types import Message

from master_kassa.bot.common import send_long
from master_kassa.services.orders import FlowError

router = Router(name="owner_qa")


class OwnerQuestion(Filter):
    async def __call__(self, message: Message, runtime) -> bool:
        return runtime.owner_qa is not None and await runtime.owner_qa.allowed(message.from_user.id)


@router.message(Command("digest"))
async def digest(message: Message, runtime):
    await send_long(message, await runtime.owner_qa.digest(message.from_user.id))


@router.message(Command("unpaid"))
async def unpaid(message: Message, runtime):
    await send_long(message, await runtime.owner_qa.unpaid(message.from_user.id))


@router.message(StateFilter(None), F.text, ~F.text.startswith("/"), OwnerQuestion())
async def question(message: Message, runtime):
    await send_long(message, await runtime.owner_qa.answer(message.from_user.id, message.text))


@router.message(StateFilter(None), F.voice, OwnerQuestion())
async def voice_question(message: Message, bot: Bot, runtime):
    if message.voice.duration > 240 or (message.voice.file_size or 0) > 19_000_000:
        raise FlowError("Пришлите запись до 4 минут или задайте вопрос текстом.")
    with TemporaryDirectory(prefix="master-kassa-owner-") as folder:
        file = Path(folder) / "question.ogg"
        await bot.download(message.voice, destination=file)
        transcript = await runtime.stt.transcribe(file)
    await send_long(message, await runtime.owner_qa.answer(message.from_user.id, transcript))
