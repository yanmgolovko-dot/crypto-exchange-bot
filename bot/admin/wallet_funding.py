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
from bot.services.crypto_api import crypto_api
from bot.services.shop_tariff import estimate_restock_rate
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
    return WalletFunding(**{field: data[field] for field in WalletFunding.__dataclass_fields__ if field in data})


def _summary(funding: WalletFunding) -> str:
    coin = funding.coin
    unit_cost = round(Decimal(funding.credited_cost).scaleb(8) / funding.wallet_credit)
    if funding.net_only:
        return (
            f"Кошелёк #{funding.wallet_id} · {coin}\n"
            f"Потрачено: {_money(funding.rub_kopecks)} · {Decimal(funding.usdt_units).scaleb(-6):f} USDT\n"
            f"Поступило: {_coins(funding.wallet_credit)} {coin}\n"
            f"Курс закупки USDT: {_money(round(Decimal(funding.rub_kopecks) * 1_000_000 / funding.usdt_units))}\n"
            f"Себестоимость 1 {coin}: {_money(unit_cost)} с учётом комиссий\n"
            f"Хеш: <code>{escape_html(funding.tx_hash)}</code>"
        )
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
    if data["step"] == 0:
        return ("<b>Закупка · " + data["coin"] + "</b>\n\nВведите три числа через пробел: "
                "рубли за всю партию, потраченные USDT и фактическое поступление на кошелёк после комиссий.\n"
                "Пример: <code>8000 100 0,98</code>\n\nДля детализации переводов введите "
                "рубли / USDT / купленные монеты до вывода.")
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
        lines.append(f"Комиссии по детализированным переводам: Bybit {_coins(bybit_fee)} · KuCoin {_coins(kucoin_fee)} {coin}")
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


@router.callback_query(F.data.regexp(r"^funding_for_order_[1-9][0-9]*$"))
async def funding_for_order(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    order_id = int(callback.data.rsplit("_", 1)[1])
    order = await db.get_order(order_id)
    if not order or order.order_type != "shop" or order.fulfillment_mode != "standard" or order.status not in {"paid", "processing", "completed"}:
        await callback.answer("Закупка доступна для заявки под закупку после получения чека.", show_alert=True)
        return
    if await db.finance.get_staff_payout(order.id):
        await callback.answer("Заявка отмечена как выплата сотруднику.", show_alert=True)
        return

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="К заявке", callback_data=f"admin_order_manage_{order.id}")
    lines = [f"<b>Закупка для заявки #{order.public_order_number or order.id}</b>"]
    existing = await db.wallet_fundings.get_order_cost(order.id)
    if existing:
        funding_id, coin_cost, network_cost, rewards = existing
        lines.extend([
            f"Привязано пополнение #{funding_id}",
            f"Стоимость монет: {_money(coin_cost)}",
            f"Сеть по заявке: {_money(network_cost)}",
            f"Партнёрские начисления в учёте: {rewards:,.2f} ₽",
            f"После этих затрат: {order.amount_rub - (coin_cost + network_cost) / 100 - rewards:,.2f} ₽",
        ])
        keyboard.button(text="Открыть пополнение", callback_data=f"funding_view_{funding_id}")
    else:
        rates = await crypto_api.get_all_prices()
        market = rates.get(order.crypto_type)
        lines.append(f"К оплате по заявке: {order.amount_rub:,.2f} ₽")
        lines.append(f"Надценка при оформлении: {order.commission_rub:,.2f} ₽")
        if market:
            tariff = await db.settings.get_shop_tariff(order.crypto_type)
            rate = float(estimate_restock_rate(market, tariff))
            estimate = (order.amount_crypto + (order.network_fee_crypto or 0)) * rate
            lines += [
                f"По рынку сейчас: {market:,.2f} ₽ за 1 {order.crypto_type}",
                f"Оценка закупки и сети: {estimate:,.2f} ₽",
                f"Оценка остатка до партнёрских расходов: {order.amount_rub - estimate:,.2f} ₽",
            ]
        else:
            lines.append("Рыночный курс сейчас недоступен.")
        lines.append("\nВыберите пополнение из журнала или внесите новое.")
        for identifier, remaining in await db.wallet_fundings.available_for_order(order.id):
            keyboard.button(text=f"Пополнение #{identifier} · {_coins(remaining)} {order.crypto_type}",
                            callback_data=f"funding_use_{order.id}_{identifier}")
        keyboard.button(text="Внести новую закупку", callback_data=f"funding_new_order_{order.id}")

    if await state.get_state() == FundingEntry.entering.state:
        await state.clear()
    await safe_edit_message(callback.message, "\n".join(lines), keyboard.adjust(1).as_markup(), parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.regexp(r"^funding_(?:use|apply)_[0-9]+_[0-9]+$"))
async def funding_use_for_order(callback: CallbackQuery):
    admin_id = callback.from_user.id
    if not await is_admin(admin_id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    action, order_id, funding_id = callback.data.split("_")[1:]
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="К закупке", callback_data=f"funding_for_order_{order_id}")
    if action == "use":
        keyboard.button(text="Подтвердить привязку", callback_data=f"funding_apply_{order_id}_{funding_id}")
        text = f"Привязать пополнение #{funding_id}? Из партии будет учтён объём заявки и её сетевой сбор."
    else:
        try:
            await db.wallet_fundings.allocate(int(funding_id), int(order_id), admin_id)
        except ValueError as error:
            await callback.answer(str(error), show_alert=True)
            return
        text = f"Пополнение #{funding_id} привязано к заявке."
    await safe_edit_message(callback.message, text, keyboard.adjust(1).as_markup())
    await callback.answer()


@router.callback_query((F.data == "funding_start") | F.data.regexp(r"^funding_new_order_[1-9][0-9]*$"))
async def funding_start(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    order_id = int(callback.data.rsplit("_", 1)[1]) if callback.data != "funding_start" else None
    order = await db.get_order(order_id) if order_id else None
    if order_id and not order:
        await callback.answer("Заявка не найдена.", show_alert=True)
        return
    keyboard = _keyboard()
    for wallet in await db.get_all_wallets(crypto_type=order.crypto_type if order else None):
        if wallet.crypto_type in {"BTC", "LTC"}:
            keyboard.button(text=f"{wallet.crypto_type} · {wallet.label or wallet.address[-8:]}",
                            callback_data=f"funding_wallet_{wallet.id}_{order_id or 0}")
    await state.clear()
    await safe_edit_message(callback.message, "Выберите кошелёк бота, на который пришла криптовалюта.",
                            reply_markup=keyboard.adjust(1).as_markup())
    await callback.answer()


@router.callback_query(F.data.regexp(r"^funding_wallet_[0-9]+(?:_[0-9]+)?$"))
async def funding_wallet(callback: CallbackQuery, state: FSMContext):
    if not await is_admin(callback.from_user.id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    _, _, wallet_id, *order = callback.data.split("_")
    wallet_id = int(wallet_id)
    order_id = (int(order[0]) or None) if order else None
    wallets = await db.get_all_wallets()
    wallet = next((item for item in wallets if item.id == wallet_id), None)
    if not wallet or wallet.crypto_type not in {"BTC", "LTC"}:
        await callback.answer("Кошелёк недоступен.", show_alert=True)
        return
    data = {"wallet_id": wallet.id, "coin": wallet.crypto_type, "step": 0, "order_id": order_id}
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
        if step == 0 and "/" not in message.text:
            parts = message.text.split()
            if len(parts) != 3:
                raise ValueError("Введите рубли, USDT и поступившие монеты через пробел.")
            credit = parse_units(parts[2], 8)
            data.update(rub_kopecks=parse_units(parts[0], 2), usdt_units=parse_units(parts[1], 6),
                        bought_units=credit, bybit_debit=credit, kucoin_credit=credit,
                        kucoin_debit=credit, wallet_credit=credit, net_only=True, step=3)
            await state.set_data(data)
            await message.answer(_prompt(data), reply_markup=_keyboard(back=True).as_markup(), parse_mode="HTML")
            return
        if step < 3:
            data["net_only"] = False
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
        data["step"] = 0 if data.get("net_only") else max(data["step"] - 1, 0)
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
    try:
        identifier = await db.wallet_fundings.record(_draft(data), callback.from_user.id, order_id=data.get("order_id"))
    except ValueError as error:
        await callback.answer(str(error), show_alert=True)
        return
    if identifier is None:
        await callback.answer("Этот хеш уже записан для кошелька или кошелёк недоступен.", show_alert=True)
        return
    await state.clear()
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="К пополнениям", callback_data="funding_menu")
    if data.get("order_id"):
        keyboard.button(text="К расчёту заявки", callback_data=f"funding_for_order_{data['order_id']}")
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
