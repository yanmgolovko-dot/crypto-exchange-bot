# bot/keyboards/reply.py
"""Reply-клавиатуры для главного меню и отмены."""

from aiogram.types import ReplyKeyboardMarkup, KeyboardButton


HOME_BUTTON = "🏠 Главное меню"


def home_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=HOME_BUTTON)]],
        resize_keyboard=True,
        is_persistent=True,
        one_time_keyboard=False,
    )


def home_input(message) -> bool:
    """Reserve these inputs before any staff or customer form consumes them."""
    text = message.text or ""
    return text == HOME_BUTTON or text.split(" ", 1)[0].split("@", 1)[0] == "/start"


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



MENU_BUTTON_TEXTS = frozenset(
    button.text
    for menu in (main_menu_keyboard(), exchange_menu_keyboard())
    for row in menu.keyboard
    for button in row
)


def cancel_keyboard() -> ReplyKeyboardMarkup:
    """
    Клавиатура с одной кнопкой "❌ Отменить".
    """
    keyboard = [[KeyboardButton(text="❌ Отменить")]]
    return ReplyKeyboardMarkup(keyboard=keyboard, resize_keyboard=True)