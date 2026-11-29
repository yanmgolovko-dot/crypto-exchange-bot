"""Настройки цены покупки из админки."""

from decimal import Decimal, InvalidOperation

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.admin.main import is_admin
from bot.services.db import db
from bot.services.shop_tariff import shop_tariff_key
from bot.utils.helpers import safe_edit_message

router = Router()

_FIELDS = {
    "percent": ("Процент надценки", "%", 2, "0", "100"),
    "minimum": ("Минимальная надценка", "₽", 2, "0", "1000000"),
    "outbound": ("Сеть при выплате клиенту", "", 0, "1", "100000000"),
    "trade": ("Торговая комиссия Bybit", "%", 4, "0", "20"),
    "bybit": ("Перевод Bybit → KuCoin", "", 0, "0", "100000000"),
    "kucoin": ("Перевод KuCoin → бот", "", 0, "0", "100000000"),
    "batch": ("Зачисление типовой партии", "", 8, "0.00000001", "1000000"),
}


class EditShopTariff(StatesGroup):
    waiting_for_value = State()


def _unit(coin: str, field: str) -> str:
    if field == "batch":
        return coin
    if field in {"outbound", "bybit", "kucoin"}:
        return "сатоши" if coin == "BTC" else "литоши"
    return _FIELDS[field][1]


def _form(coin: str, tariff: dict[str, str]):
    keyboard = InlineKeyboardBuilder()
    for field, (label, *_) in _FIELDS.items():
        value = tariff[field].replace(".", ",")
        keyboard.button(text=f"{label} · {value} {_unit(coin, field)}", callback_data=f"shop_tariff_edit:{coin}:{field}")
    keyboard.button(text="Быстрый обмен и срок отправки", callback_data=f"fulfillment:{coin}")
    keyboard.button(text="Назад к тарифам", callback_data="shop_tariffs")
    text = (
        f"<b>Тариф покупки {coin}</b>\n\n"
        "Надценка равна проценту от суммы покупки, но её нельзя уменьшить ниже заданного минимума. "
        "Закупка и отправка клиенту учитываются отдельно.\n\n"
        "Типовая партия — количество монет, которое обычно доходит до кошелька бота."
    )
    return text, keyboard.adjust(1).as_markup()


def parse_tariff_value(field: str, text: str) -> str:
    _, _, decimals, minimum, maximum = _FIELDS[field]
    clean = text.strip().replace(",", ".")
    if field == "percent" and clean.casefold() == "общий":
        return ""
    try:
        value = Decimal(clean)
    except InvalidOperation as error:
        raise ValueError("Введите число.") from error
    if (
        not value.is_finite() or "e" in clean.lower() or "_" in clean
        or not Decimal(minimum) <= value <= Decimal(maximum)
        or value.as_tuple().exponent < -decimals
    ):
        raise ValueError(f"Допустимо от {minimum} до {maximum}, знаков после запятой до {decimals}.")
    return format(value.quantize(Decimal(1).scaleb(-decimals)), "f")


@router.callback_query(F.data == "shop_tariffs")
async def tariff_menu(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    if await state.get_state() == EditShopTariff.waiting_for_value.state:
        await state.clear()
    keyboard = InlineKeyboardBuilder()
    for coin in ("BTC", "LTC"):
        keyboard.button(text=f"Тариф покупки {coin}", callback_data=f"shop_tariff:{coin}")
    keyboard.button(text="К настройкам", callback_data="admin_settings_menu")
    await safe_edit_message(callback.message, "<b>Тарифы покупки</b>", keyboard.adjust(2, 1).as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.in_({"shop_tariff:BTC", "shop_tariff:LTC"}))
async def tariff_details(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    if await state.get_state() == EditShopTariff.waiting_for_value.state:
        await state.clear()
    coin = callback.data.split(":", 1)[1]
    text, markup = _form(coin, await db.settings.get_shop_tariff(coin))
    await safe_edit_message(callback.message, text, markup, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.regexp(r"^shop_tariff_edit:(BTC|LTC):[a-z]+$"))
async def tariff_edit(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    _, coin, field = callback.data.split(":")
    if field not in _FIELDS:
        await callback.answer("Настройка не найдена.", show_alert=True)
        return
    await state.set_data({"coin": coin, "field": field})
    await state.set_state(EditShopTariff.waiting_for_value)
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Отмена", callback_data=f"shop_tariff:{coin}")
    label = _FIELDS[field][0]
    text = f"Введите новое значение для «{label}» ({_unit(coin, field)})."
    if field == "percent":
        text += " Чтобы вернуться к общей ставке, напишите «общий»."
    await safe_edit_message(callback.message, text, keyboard.as_markup())
    await callback.answer()


@router.message(EditShopTariff.waiting_for_value, F.text, ~F.text.startswith("/"))
async def tariff_save(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        await state.clear()
        return
    data = await state.get_data()
    coin, field = data["coin"], data["field"]
    try:
        value = parse_tariff_value(field, message.text)
    except ValueError as error:
        await message.answer(str(error))
        return
    await db.settings.set_setting(shop_tariff_key(coin, field), value, message.from_user.id)
    await state.clear()
    text, markup = _form(coin, await db.settings.get_shop_tariff(coin))
    await message.answer("✅ Сохранено.\n\n" + text, reply_markup=markup, parse_mode="HTML")
