"""Мастер ручного учёта пополнения кошелька."""

from decimal import Decimal
from secrets import token_hex

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.admin.main import is_admin
from bot.services.db import db
from bot.services.db.wallet_funding_repository import WalletFunding
from bot.services.wallet_funding import parse_units
from bot.utils.helpers import escape_html, safe_edit_message
from bot.utils.tx_validator import validate_tx_hash

router = Router()


class FundingEntry(StatesGroup):
    entering = State()


_STEPS = (
    ("Закупка на Bybit", "Стоимость в рублях / потрачено USDT / куплено монет после комиссии",
     "8000 / 100 / 1", (("rub_kopecks", 2), ("usdt_units", 6), ("bought_units", 8))),
    ("Bybit → KuCoin", "Списано с Bybit / зачислено на KuCoin",
     "1 / 0,99", (("bybit_debit", 8), ("kucoin_credit", 8))),
    ("KuCoin → кошелёк бота", "Списано с KuCoin / зачислено на кошелёк бота",
     "0,99 / 0,98", (("kucoin_debit", 8), ("wallet_credit", 8))),
    ("Хеш поступления", "Вставьте хеш перевода с KuCoin на кошелёк бота.", "", ()),
)


def _money(units: int) -> str:
    return f"{Decimal(units).scaleb(-2):,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def _coins(units: int) -> str:
    return f"{Decimal(units).scaleb(-8):.8f}".rstrip("0").rstrip(".")


def _keyboard(back: bool = False):
    keyboard = InlineKeyboardBuilder()
    if back:
        keyboard.button(text="Назад", callback_data="funding_back")
    keyboard.button(text="Отмена", callback_data="funding_menu")
    return keyboard


def _draft(data: dict) -> WalletFunding:
    return WalletFunding(**{field: data[field] for field in WalletFunding.__dataclass_fields__})


def _summary(funding: WalletFunding) -> str:
    coin = funding.coin
    unit_cost = round(Decimal(funding.credited_cost).scaleb(8) / funding.wallet_credit)
    return (
        f"Кошелёк бота #{funding.wallet_id} · {coin}\n"
        f"Закуплено: {_coins(funding.bought_units)} {coin} за {_money(funding.rub_kopecks)}\n"
        f"Потрачено: {Decimal(funding.usdt_units).scaleb(-6):f} USDT\n\n"
        f"Bybit → KuCoin: {_coins(funding.bybit_debit)} → {_coins(funding.kucoin_credit)} {coin}\n"
        f"Комиссия Bybit: {_coins(funding.bybit_debit - funding.kucoin_credit)} {coin}\n"
        f"KuCoin → бот: {_coins(funding.kucoin_debit)} → {_coins(funding.wallet_credit)} {coin}\n"
        f"Комиссия KuCoin: {_coins(funding.kucoin_debit - funding.wallet_credit)} {coin}\n"
        f"Осталось на KuCoin из закупки: {_coins(funding.kucoin_credit - funding.kucoin_debit)} {coin}\n\n"
        f"<b>Зачисление: {_coins(funding.wallet_credit)} {coin}</b>\n"
        f"<b>Себестоимость зачисления: {_money(funding.credited_cost)}</b>\n"
        f"Себестоимость 1 {coin}: {_money(unit_cost)}\n"
        f"Хеш: <code>{escape_html(funding.tx_hash)}</code>"
    )


def _prompt(data: dict) -> str:
    title, labels, example, _ = _STEPS[data["step"]]
    example_line = f"\nПример: <code>{example}</code>" if example else ""
    return f"<b>{title} · {data['coin']}</b>\n\n{labels}{example_line}"


@router.callback_query(F.data == "funding_menu")
async def funding_menu(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    if await state.get_state() == FundingEntry.entering.state:
        await state.clear()
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Добавить пополнение", callback_data="funding_start")
    lines = ["<b>Пополнения кошельков</b>"]
    for coin, credit, cost, bybit_fee, kucoin_fee in await db.wallet_fundings.totals():
        lines.append(f"\n{coin}: поступило {_coins(credit)} · закупочная стоимость {_money(cost)}")
        lines.append(f"Комиссии: Bybit {_coins(bybit_fee)} · KuCoin {_coins(kucoin_fee)} {coin}")
    rows = await db.wallet_fundings.list_recent()
    if rows:
        lines.append("\nПоследние записи")
    for identifier, coin, credit, cost, _ in rows:
        keyboard.button(
            text=f"#{identifier} · {_coins(credit)} {coin} · {_money(cost)}",
            callback_data=f"funding_view_{identifier}",
        )
    keyboard.button(text="К финансам", callback_data="admin_finance_menu")
    await safe_edit_message(callback.message, "\n".join(lines), reply_markup=keyboard.adjust(1).as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "funding_start")
async def funding_start(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    keyboard = _keyboard()
    for wallet in await db.get_all_wallets():
        if wallet.crypto_type in {"BTC", "LTC"}:
            keyboard.button(text=f"{wallet.crypto_type} · {wallet.label or wallet.address[-8:]}",
                            callback_data=f"funding_wallet_{wallet.id}")
    await state.clear()
    await safe_edit_message(callback.message, "Выберите кошелёк бота, на который пришла криптовалюта.",
                            reply_markup=keyboard.adjust(1).as_markup())
    await callback.answer()


@router.callback_query(F.data.regexp(r"^funding_wallet_[0-9]+$"))
async def funding_wallet(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    wallet_id = int(callback.data.rsplit("_", 1)[1])
    wallets = await db.get_all_wallets()
    wallet = next((item for item in wallets if item.id == wallet_id), None)
    if not wallet or wallet.crypto_type not in {"BTC", "LTC"}:
        await callback.answer("Кошелёк недоступен.", show_alert=True)
        return
    data = {"wallet_id": wallet.id, "coin": wallet.crypto_type, "step": 0}
    await state.set_data(data)
    await state.set_state(FundingEntry.entering)
    await safe_edit_message(callback.message, _prompt(data),
                            reply_markup=_keyboard().as_markup(), parse_mode="HTML")
    await callback.answer()


@router.message(FundingEntry.entering, F.text, ~F.text.startswith("/"))
async def funding_input(message: Message, state: FSMContext):
    if not await is_admin(message.from_user.id):
        return
    data = await state.get_data()
    step = data["step"]
    try:
        if step < 3:
            fields = _STEPS[step][3]
            values = message.text.split("/")
            if len(values) != len(fields):
                raise ValueError("Введите значения через косую черту, как в примере.")
            data.update({key: parse_units(value, places) for (key, places), value in zip(fields, values)})
            if step == 1 and not data["kucoin_credit"] <= data["bybit_debit"] <= data["bought_units"]:
                raise ValueError("Зачисление KuCoin и списание Bybit должны сходиться с объёмом закупки.")
            if step == 2 and not data["wallet_credit"] <= data["kucoin_debit"] <= data["kucoin_credit"]:
                raise ValueError("Зачисление в бот и списание KuCoin должны сходиться с первым переводом.")
            data["step"] += 1
            await state.set_data(data)
            await message.answer(_prompt(data), reply_markup=_keyboard(back=True).as_markup(), parse_mode="HTML")
            return

        tx_hash = message.text.strip().lower()
        valid, error = validate_tx_hash(data["coin"], tx_hash)
        if not valid:
            raise ValueError(error)
        data.update(tx_hash=tx_hash, token=token_hex(6))
        draft = _draft(data)
        await state.set_data(data)
        keyboard = _keyboard(back=True)
        keyboard.button(text="Подтвердить", callback_data=f"funding_save_{data['token']}")
        await message.answer("<b>Проверьте пополнение</b>\n\n" + _summary(draft),
                             reply_markup=keyboard.adjust(1).as_markup(), parse_mode="HTML")
    except ValueError as error:
        await message.answer(str(error))


@router.callback_query(FundingEntry.entering, F.data == "funding_back")
async def funding_back(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    data = await state.get_data()
    if data.pop("token", None) is None:
        data["step"] = max(data["step"] - 1, 0)
    await state.set_data(data)
    await safe_edit_message(callback.message, _prompt(data),
                            reply_markup=_keyboard(back=data["step"] > 0).as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("funding_save_"))
async def funding_save(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    data = await state.get_data()
    if not data.get("token") or callback.data != f"funding_save_{data['token']}":
        await callback.answer("Этот черновик уже закрыт или изменился.", show_alert=True)
        return
    identifier = await db.wallet_fundings.record(_draft(data), callback.from_user.id)
    if identifier is None:
        await callback.answer("Этот хеш уже записан для кошелька или кошелёк недоступен.", show_alert=True)
        return
    await state.clear()
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="К пополнениям", callback_data="funding_menu")
    await safe_edit_message(callback.message, f"Пополнение #{identifier} записано.", reply_markup=keyboard.as_markup())
    await callback.answer()


@router.callback_query(F.data.regexp(r"^funding_view_[0-9]+$"))
async def funding_view(callback: CallbackQuery):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    identifier = int(callback.data.rsplit("_", 1)[1])
    data = await db.wallet_fundings.get(identifier)
    if not data:
        await callback.answer("Запись не найдена.", show_alert=True)
        return
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="К пополнениям", callback_data="funding_menu")
    text = f"<b>Пополнение #{identifier}</b>\n{data['created_at']} UTC · администратор {data['created_by']}\n\n"
    await safe_edit_message(callback.message, text + _summary(_draft(data)),
                            reply_markup=keyboard.as_markup(), parse_mode="HTML")
    await callback.answer()
