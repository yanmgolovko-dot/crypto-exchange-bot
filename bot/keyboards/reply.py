# bot/keyboards/reply.py
"""Reply-клавиатуры для главного меню и отмены."""

from aiogram.types import ReplyKeyboardMarkup, KeyboardButton


def main_menu_keyboard() -> ReplyKeyboardMarkup:
    """
    Главное меню покупки BTC и LTC.
    """
    keyboard = [
        [KeyboardButton(text="Купить BTC"), KeyboardButton(text="Купить LTC")],
        [KeyboardButton(text="📋 Мои заявки"), KeyboardButton(text="👤 Личный кабинет")],
        [KeyboardButton(text="💬 Поддержка"), KeyboardButton(text="❓ Помощь")],
        [KeyboardButton(text="📝 Отзывы"), KeyboardButton(text="🎰 Колесо Фортуны")],
        [KeyboardButton(text="🔄 Сменить режим")],
    ]
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True, input_field_placeholder="Выберите действие")


def exchange_menu_keyboard() -> ReplyKeyboardMarkup:
    """Главное меню режима обмена."""
    keyboard = [
        [KeyboardButton(text="🔴 Купить (Обмен)"), KeyboardButton(text="🟢 Продать (Обмен)")],
        [KeyboardButton(text="📋 Мои заявки"), KeyboardButton(text="👤 Личный кабинет")],
        [KeyboardButton(text="💬 Поддержка"), KeyboardButton(text="❓ Помощь")],
        [KeyboardButton(text="📝 Отзывы"), KeyboardButton(text="🎰 Колесо Фортуны")],
        [KeyboardButton(text="🔄 Сменить режим")],
    ]
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True, input_field_placeholder="Выберите действие")



def cancel_keyboard() -> ReplyKeyboardMarkup:
    """
    Клавиатура с одной кнопкой "❌ Отменить".
    """
    keyboard = [[KeyboardButton(text="❌ Отменить")]]
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True)