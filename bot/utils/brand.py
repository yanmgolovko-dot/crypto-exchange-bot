"""Клиентские экраны Grand715 в Telegram."""
from pathlib import Path

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile

ASSETS = Path(__file__).resolve().parents[1] / "assets" / "grand715"


async def send_screen(bot, chat_id, screen, text, *, reply_markup=None, parse_mode="HTML"):
    animation = ASSETS / f"{screen}.mp4"
    options = dict(reply_markup=reply_markup, parse_mode=parse_mode)
    if animation.is_file() and len(text) <= 1024:
        try:
            return await bot.send_animation(chat_id, FSInputFile(animation), caption=text, **options)
        except TelegramBadRequest:
            pass
    return await bot.send_message(chat_id, text, **options)
