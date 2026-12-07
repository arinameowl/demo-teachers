"""Owner-only launcher for the private English Daily staging Mini App."""
from urllib.parse import urlparse

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, WebAppInfo

import config

router = Router()


@router.message(Command("englishdaily"))
async def cmd_english_daily_preview(message: Message):
    user_id = message.from_user.id if message.from_user else None
    if user_id not in config.ENGLISH_DAILY_ADMIN_IDS:
        return

    url = config.ENGLISH_DAILY_PREVIEW_URL
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        await message.answer("Ссылка на закрытую тестовую версию еще не настроена.")
        return

    keyboard = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="Открыть English Daily preview",
            web_app=WebAppInfo(url=url),
        )
    ]])
    await message.answer(
        "Закрытая тестовая версия English Daily. Доступ есть только у вашего Telegram-аккаунта.",
        reply_markup=keyboard,
    )
