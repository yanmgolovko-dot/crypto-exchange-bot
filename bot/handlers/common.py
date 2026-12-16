# bot/handlers/common.py
"""
Общий хендлер для отлова всех неперехваченных сообщений.
Используется для диагностики: логирует тип сообщения и отвечает администраторам.
"""

import logging
from aiogram import Router
from aiogram.types import Message

from bot.config.settings import config

logger = logging.getLogger(__name__)
router = Router()


@router.message()
async def catch_all_messages(message: Message):
    """
    Перехватывает все сообщения, которые не обработаны другими хендлерами.
    Логирует тип сообщения и, если отправитель – администратор, отправляет ему уведомление.
    """
    user_id = message.from_user.id
    logger.info("Необработанное сообщение %s от %s", message.content_type, user_id)

    # Отвечаем только администраторам, чтобы не спамить обычным пользователям
    if user_id in config.ADMIN_IDS:
        await message.answer("Сообщение не обработано. Для возврата в меню используй /start.")
