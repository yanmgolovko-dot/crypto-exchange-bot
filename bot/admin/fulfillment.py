from decimal import Decimal

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.admin.main import is_admin
from bot.services.db import db
from bot.services.fulfillment import FIELDS, fulfillment_key, fulfillment_settings, parse_fulfillment_value
from bot.utils.helpers import safe_edit_message

router = Router()


class EditFulfillment(StatesGroup):
    entering_value = State()


async def _settings_screen(coin: str):
    settings = await fulfillment_settings(db.settings, coin)
    keyboard = InlineKeyboardBuilder()
    label = "Выключить быстрый обмен" if settings["enabled"] else "Включить быстрый обмен"
    keyboard.button(text=label, callback_data=f"fulfillment_flip:{coin}")
    for field, (name, decimal_places, *_) in FIELDS.items():
        value = Decimal(settings[field]).scaleb(-decimal_places).normalize()
        keyboard.button(text=f"{name} · {value:f}", callback_data=f"fulfillment_edit:{coin}:{field}")
    keyboard.button(text="К тарифам", callback_data="shop_tariffs")
    text = (
        f"<b>Исполнение покупки {coin}</b>\n\n"
        "Быстрый вариант показывается при наличии свободного резерва и готовых реквизитов. "
        "Время отправки отсчитывается после проверки оплаты."
    )
    return text, keyboard.adjust(1).as_markup()


@router.callback_query(F.data.regexp(r"^fulfillment(?:_flip)?:(BTC|LTC)$"))
async def show_fulfillment(callback: CallbackQuery, state: FSMContext):
    admin_id = callback.from_user.id
    if not await is_admin(admin_id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    if await state.get_state() == EditFulfillment.entering_value.state:
        await state.clear()
    action, coin = callback.data.split(":")
    if action == "fulfillment_flip":
        key = fulfillment_key(coin, "enabled")
        current = await db.settings.get_setting(key, "0")
        await db.settings.set_setting(key, "0" if current == "1" else "1", admin_id)
    text, keyboard = await _settings_screen(coin)
    await safe_edit_message(callback.message, text, keyboard, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.regexp(r"^fulfillment_edit:(BTC|LTC):[a-z_]+$"))
async def edit_fulfillment(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    _, coin, field = callback.data.split(":")
    if field not in FIELDS:
        await callback.answer("Настройка не найдена.", show_alert=True)
        return
    await state.set_data({"coin": coin, "field": field})
    await state.set_state(EditFulfillment.entering_value)
    keyboard = InlineKeyboardBuilder().button(text="Отмена", callback_data=f"fulfillment:{coin}")
    await safe_edit_message(callback.message, f"Введите новое значение · {FIELDS[field][0]}",
                            keyboard.as_markup())
    await callback.answer()


@router.message(EditFulfillment.entering_value, F.text, ~F.text.startswith("/"))
async def save_fulfillment(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        await state.clear()
        return
    data = await state.get_data()
    try:
        value = parse_fulfillment_value(data["field"], message.text)
    except ValueError:
        await message.answer("Введите число в допустимом диапазоне.")
        return
    await db.settings.set_setting(fulfillment_key(data["coin"], data["field"]), str(value), message.from_user.id)
    text, keyboard = await _settings_screen(data["coin"])
    await state.clear()
    await message.answer("✅ Сохранено.\n\n" + text, reply_markup=keyboard, parse_mode="HTML")
