"""One calculator shared by shop and P2P. Decimal input is bounded before conversion."""

import re
from aiogram.utils.keyboard import InlineKeyboardBuilder


def valid_number(text, decimals):
    return bool(re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1," + str(decimals) + "})?", text))


def number_pad(back):
    kb = InlineKeyboardBuilder()
    for digit in "123456789.0":
        kb.button(text=digit, callback_data="keypad:" + digit)
    kb.button(text="⌫", callback_data="keypad:del")
    kb.button(text="Сброс", callback_data="keypad:clear")
    kb.button(text="Рассчитать →", callback_data="keypad:ok")
    kb.button(text="‹ Назад", callback_data=back)
    return kb.adjust(3, 3, 3, 3, 2, 1).as_markup()
