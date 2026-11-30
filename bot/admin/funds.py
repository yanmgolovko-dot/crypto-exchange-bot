"""Admin controls for allocating and recording treasury funds."""

from decimal import Decimal
from html import escape

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.admin.main import is_admin
from bot.services.db import db
from bot.services.db.funds_repository import FUNDS
from bot.services.wallet_funding import parse_units
from bot.utils.helpers import safe_edit_message
from bot.utils.tx_validator import validate_tx_hash

router = Router()


class FundEntry(StatesGroup):
    shares = State()
    wallet = State()
    payout = State()
    confirm_payout = State()


def rubles(kopecks: int) -> str:
    sign = "−" if kopecks < 0 else ""
    whole, fraction = divmod(abs(kopecks), 100)
    whole_text = f"{whole:,}".replace(",", " ")
    return f"{sign}{whole_text},{fraction:02d} ₽"


def menu_button():
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="К фондам", callback_data="treasury_menu")
    return keyboard.as_markup()


@router.callback_query(F.data == "treasury_menu")
async def funds_menu(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    enabled, rows, missing = await db.funds.overview()
    keyboard = InlineKeyboardBuilder()
    lines = ["<b>Фонды Grand</b>", ""]
    if enabled:
        lines.append(f"Завершённых заявок без себестоимости: {missing}")
    else:
        lines.append("Распределение выключено. Проверьте доли перед включением.")
        keyboard.button(text="Включить для новых заявок", callback_data="treasury_enable")
    for code, (label, _) in FUNDS.items():
        share, coin, address, accrued, spent = rows[code]
        wallet = f"{coin} · …{escape(address[-8:])}" if address else "адрес не задан"
        lines.extend([
            "", f"<b>{label} · {share}%</b>", f"Начислено {rubles(accrued)} · Выплачено {rubles(spent)}",
            f"Остаток {rubles(accrued - spent)} · {wallet}",
        ])
        keyboard.button(text=label, callback_data=f"treasury_view_{code}")
    lines.extend(["", "Остатки фондов в рублях отражают учёт. Балансы кошельков проверяются при переводе отдельно."])
    keyboard.button(text="Изменить доли", callback_data="treasury_shares")
    keyboard.button(text="К финансам", callback_data="admin_finance_menu")
    await safe_edit_message(callback.message, "\n".join(lines), reply_markup=keyboard.adjust(1).as_markup(), parse_mode="HTML")


@router.callback_query(F.data.regexp(r"^treasury_view_(hosting|growth|operators|reserve)$"))
async def fund_view(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    code = callback.data.rsplit("_", 1)[1]
    _, rows, _ = await db.funds.overview()
    share, coin, address, accrued, spent = rows[code]
    text = f"<b>{FUNDS[code][0]} · {share}%</b>\n\nОстаток {rubles(accrued - spent)}"
    if address:
        text += f"\nАдрес {coin}\n<code>{escape(address)}</code>"
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Указать адрес", callback_data=f"treasury_wallet_{code}")
    if address and accrued > spent:
        keyboard.button(text="Учесть сделанный перевод", callback_data=f"treasury_payout_{code}")
    keyboard.button(text="К фондам", callback_data="treasury_menu")
    await safe_edit_message(callback.message, text, reply_markup=keyboard.adjust(1).as_markup(), parse_mode="HTML")


@router.callback_query(F.data.regexp(r"^treasury_(enable|shares|(wallet|payout)_(hosting|growth|operators|reserve))$"))
async def fund_action(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    await callback.answer()
    await state.clear()
    action, *params = callback.data.removeprefix("treasury_").split("_")
    if action == "enable":
        await db.funds.enable()
        await callback.message.answer("Учёт включён для заявок, созданных после включения.", reply_markup=menu_button())
        return
    if action == "shares":
        await state.set_state(FundEntry.shares)
        prompt = "Введите четыре целых процента через пробел: хостинг, развитие, операторы, резерв. Сумма 100. Например: 20 30 30 20."
    else:
        code = params[0]
        await state.update_data(fund_code=code)
        if action == "wallet":
            await state.set_state(FundEntry.wallet)
            prompt = "Введите сеть и публичный адрес через пробел. Поддерживаются BTC и LTC."
        else:
            _, rows, _ = await db.funds.overview()
            _, coin, address, accrued, spent = rows[code]
            if not address or accrued <= spent:
                await callback.message.answer("У фонда нет адреса или остатка.", reply_markup=menu_button())
                return
            await state.update_data(coin=coin, address=address)
            await state.set_state(FundEntry.payout)
            prompt = (
                f"Адрес назначения {coin}\n<code>{escape(address)}</code>\n"
                f"Учётный остаток {rubles(accrued - spent)}\n\n"
                "После перевода введите три значения через пробел: сумма списания в рублях, "
                f"зачислено в {coin}, хеш транзакции."
            )
    await callback.message.answer(prompt, reply_markup=menu_button(), parse_mode="HTML")


@router.message(FundEntry.shares, F.text, ~F.text.startswith("/"))
@router.message(FundEntry.wallet, F.text, ~F.text.startswith("/"))
@router.message(FundEntry.payout, F.text, ~F.text.startswith("/"))
async def fund_input(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    step = await state.get_state()
    data = await state.get_data()
    fields = message.text.split()
    try:
        if step == FundEntry.shares.state:
            if len(fields) != 4 or any(not value.isascii() or not value.isdecimal() or len(value) > 3 for value in fields):
                raise ValueError("Введите четыре целых процента через пробел.")
            await db.funds.set_shares([int(value) for value in fields])
        elif step == FundEntry.wallet.state:
            if len(fields) != 2:
                raise ValueError("Введите сеть BTC или LTC и публичный адрес.")
            await db.funds.set_wallet(data["fund_code"], fields[0].upper(), fields[1])
        else:
            if len(fields) != 3:
                raise ValueError("Введите сумму в рублях, зачисленную крипту и хеш.")
            kopecks = parse_units(fields[0], 2)
            units = parse_units(fields[1], 8)
            tx_hash = fields[2].lower()
            if not validate_tx_hash(data["coin"], tx_hash)[0]:
                raise ValueError("Вставьте полный хеш перевода.")
            await state.update_data(kopecks=kopecks, units=units, tx_hash=tx_hash)
            await state.set_state(FundEntry.confirm_payout)
            keyboard = InlineKeyboardBuilder()
            keyboard.button(text="Подтвердить запись", callback_data="treasury_confirm")
            keyboard.button(text="К фондам", callback_data="treasury_menu")
            await message.answer(
                f"Учесть перевод {rubles(kopecks)} в фонд «{FUNDS[data['fund_code']][0]}»?\n"
                f"Зачислено: {Decimal(units).scaleb(-8):.8f} {data['coin']}\n"
                f"Назначение: <code>{escape(data['address'])}</code>\n<code>{escape(tx_hash)}</code>",
                reply_markup=keyboard.adjust(1).as_markup(),
                parse_mode="HTML",
            )
            return
    except ValueError as error:
        await message.answer(str(error), reply_markup=menu_button())
        return
    await state.clear()
    await message.answer("Сохранено.", reply_markup=menu_button())


@router.callback_query(FundEntry.confirm_payout, F.data == "treasury_confirm")
async def fund_confirm(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    data = await state.get_data()
    try:
        await db.funds.record_payout(
            data["fund_code"], data["coin"], data["address"], data["kopecks"],
            data["units"], data["tx_hash"], callback.from_user.id,
        )
    except ValueError as error:
        await callback.answer(str(error), show_alert=True)
        return
    await state.clear()
    await safe_edit_message(callback.message, "Перевод учтён в фонде.", reply_markup=menu_button())
    await callback.answer()
