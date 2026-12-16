# bot/handlers/help.py
"""
Обработчики для раздела помощи и поддержки.
Содержит функции для отображения меню помощи, ответов на часто задаваемые вопросы
и отправки контактной информации поддержки.
"""

import logging
from aiogram import Router, F
from aiogram.types import Message, CallbackQuery
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.utils.cards import card, replace_card
from bot.keyboards import help_keyboard

# Настройка логгера для текущего модуля
logger = logging.getLogger(__name__)
router = Router()
SUPPORT_USERNAME = "GrandGaranti"
SUPPORT_URL = f"https://t.me/{SUPPORT_USERNAME}"


@router.message(F.text == "❓ Помощь")
async def help_menu(message: Message):
    """
    Обработчик нажатия кнопки «❓ Помощь» в главном меню.
    Отправляет пользователю список доступных разделов помощи в виде инлайн-кнопок.
    """
    user_id = message.from_user.id
    logger.info(f"[{user_id}] Пользователь открыл раздел помощи")

    text = (
        "❓ <b>Раздел помощи</b>\n\n"
        "Что хочешь узнать?"
    )

    await card(message, "help", text, reply_markup=help_keyboard(SUPPORT_URL), parse_mode="HTML")
    logger.debug(f"[{user_id}] Отправлено меню помощи с клавиатурой")


@router.message(F.text == "💬 Поддержка")
async def support(message: Message):
    """
    Обработчик нажатия кнопки «💬 Поддержка» в главном меню.
    Отправляет пользователю контактные данные службы поддержки.
    """
    await _show_support(message)


@router.callback_query(F.data == "grand_help")
async def grand_help(callback: CallbackQuery):
    await callback.answer()
    await _show_support(callback.message)


async def _show_support(message: Message):
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Написать в поддержку", url=SUPPORT_URL)
    if message.chat.type == "private":
        keyboard.button(text="🦊 Помощник по заявке",callback_data="fox:menu")
        keyboard.button(text="Обращения в боте", callback_data="support_entry")
    keyboard.button(text="Главное меню", callback_data="user_back_main")
    await card(
        message, "help",
        f"🎧 <b>Лис на связи</b>\n\nПоддержка · @{SUPPORT_USERNAME}\n"
        "Укажи номер заявки и опиши, что произошло.\n\n"
        "Не отправляй пароли, коды из СМС и секретную фразу кошелька.",
        reply_markup=keyboard.adjust(1).as_markup(),
    )


@router.callback_query(F.data.startswith("help_"))
async def help_callback(callback: CallbackQuery):
    """
    Обработчик нажатий на инлайн-кнопки в разделе помощи.
    Извлекает тему из callback_data и отправляет соответствующий текст.
    """
    user_id = callback.from_user.id
    topic = callback.data.split("_", 1)[1]  # получаем тему (например, "how_to_buy")
    logger.info(f"[{user_id}] Пользователь выбрал тему помощи: {topic}")

    # Словарь с текстами для каждой темы
    texts = {
        "how_to_buy": (
            "📝 <b>Как купить BTC или LTC</b>\n\n"
            "1. В главном меню нажми «Купить BTC или LTC» и выбери монету.\n"
            "2. Укажи сумму в рублях или монетах. Если есть промокод, введи его.\n"
            "3. Пришли адрес кошелька. Проверь сеть, адрес и итоговую сумму.\n"
            "4. Выбери способ исполнения и дождись реквизитов в заявке.\n"
            "5. После перевода прикрепи банковский чек в формате PDF.\n\n"
            "Следи за статусом в разделе «Мои заявки»."
        ),
        "processing_time": (
            "⏱ <b>Когда придут монеты?</b>\n\n"
            "Ориентир отправки указан в заявке. Отсчёт начинается после проверки оплаты. "
            "Срок зачисления зависит от подтверждений сети.\n\n"
            "Если время вышло, отправь номер заявки в поддержку."
        ),
        "payment_methods": (
            "💳 <b>Как оплатить заявку</b>\n\n"
            "Используй реквизиты из текущей заявки. Перед переводом сверь сумму, банк и получателя. "
            "Если срок оплаты истёк, сначала напиши в поддержку."
        ),
        "security": (
            "🔐 <b>Как защитить свои средства</b>\n\n"
            "Проверь адрес и сеть кошелька. Перевод в неверную сеть можно потерять.\n\n"
            "Никому не сообщай пароли, коды из СМС, приватные ключи и секретную фразу кошелька. "
            "Если есть сомнения, остановись и обратись в поддержку."
        )
    }

    # Получаем текст по теме или сообщение по умолчанию
    text = texts.get(topic, "Информация не найдена")
    logger.debug(f"[{user_id}] Текст для темы {topic} подготовлен")

    # Создаём клавиатуру для возврата в меню помощи
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="🔙 Назад", callback_data="back_to_help")

    # Отправляем/редактируем сообщение с текстом и кнопкой возврата
    await replace_card(callback.message, "help", text, reply_markup=keyboard.as_markup(), parse_mode="HTML")
    logger.debug(f"[{user_id}] Сообщение с темой {topic} отправлено")
    await callback.answer()


@router.callback_query(F.data == "back_to_help")
async def back_to_help(callback: CallbackQuery):
    """
    Обработчик кнопки «🔙 Назад» из подразделов помощи.
    Возвращает пользователя к основному меню помощи.
    """
    user_id = callback.from_user.id
    logger.info(f"[{user_id}] Пользователь вернулся в главное меню помощи")

    text = (
        "❓ <b>Раздел помощи</b>\n\n"
        "Что хочешь узнать?"
    )
    # Заменяем текущее сообщение на меню помощи
    await replace_card(callback.message, "help", text, reply_markup=help_keyboard(SUPPORT_URL), parse_mode="HTML")
    logger.debug(f"[{user_id}] Главное меню помощи восстановлено")
    await callback.answer()
