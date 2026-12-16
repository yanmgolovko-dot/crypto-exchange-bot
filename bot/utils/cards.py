"""Grand715 artwork for private chats. Keep operational text and actions usable without images."""
import logging
from bot.utils.panel import current
import os
from pathlib import Path

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import FSInputFile, InputMediaPhoto, Message

logger = logging.getLogger(__name__)
ART = Path(__file__).resolve().parents[1] / "assets" / "grand715"
# Telegram file IDs are bot-specific. Only static, non-personal images enter the cache.
_files: dict[tuple[int, str], str] = {}


def _photo(bot, scene, text):
    if os.getenv("GRAND715_ART", "1") == "0" or len(text.encode("utf-16-le")) > 2048:
        return None
    path = ART / f"{scene}.jpg"
    if not path.is_file():
        return None
    return _files.get((bot.id, scene)) or FSInputFile(path)


def _remember(bot, scene, result):
    if isinstance(result, Message) and result.photo:
        _files[bot.id, scene] = result.photo[-1].file_id


async def deliver(bot, chat_id, scene, text, *, reply_markup=None, parse_mode="HTML"):
    image = _photo(bot, scene, text)
    if image:
        try:
            result = await bot.send_photo(
                chat_id=chat_id, photo=image, caption=text,
                reply_markup=reply_markup, parse_mode=parse_mode,
            )
            _remember(bot, scene, result)
            return result
        except (TelegramBadRequest, OSError):
            _files.pop((bot.id, scene), None)
            logger.warning("Cannot send %s artwork, using text", scene)
    return await bot.send_message(
        chat_id=chat_id, text=text, reply_markup=reply_markup, parse_mode=parse_mode,
    )


async def card(message, scene, text, *, reply_markup=None, parse_mode="HTML"):
    panel = current.get()
    if panel and message.chat.id == panel.uid:
        return await panel.draw(scene, text, reply_markup, parse_mode)
    if message.chat.type != "private":
        return await message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)
    return await deliver(message.bot, message.chat.id, scene, text,
                         reply_markup=reply_markup, parse_mode=parse_mode)


async def replace_card(message, scene, text, *, reply_markup=None, parse_mode="HTML"):
    """Update an inline menu, including pre-upgrade text messages and long histories."""
    panel = current.get()
    if panel and message.chat.id == panel.uid:
        return await panel.draw(scene, text, reply_markup, parse_mode)
    image = _photo(message.bot, scene, text) if message.chat.type == "private" else None
    try:
        if image:
            result = await message.edit_media(
                media=InputMediaPhoto(media=image, caption=text, parse_mode=parse_mode),
                reply_markup=reply_markup,
            )
            _remember(message.bot, scene, result)
            return result
        if not message.photo:
            return await message.edit_text(text, reply_markup=reply_markup, parse_mode=parse_mode)
    except (TelegramBadRequest, OSError) as exc:
        if "message is not modified" in str(exc).lower():
            return None
        _files.pop((message.bot.id, scene), None)
    # A long caption cannot be edited into a plain text message. Only retire
    # the previous keyboard after the full replacement was delivered.
    result = await message.answer(text, reply_markup=reply_markup, parse_mode=parse_mode)
    if message.reply_markup:
        try:
            await message.edit_reply_markup(reply_markup=None)
        except TelegramBadRequest:
            logger.info("Previous keyboard is unavailable")
    return result
