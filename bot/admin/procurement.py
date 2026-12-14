"""Пошаговая закупка под оплаченную заявку."""

from decimal import Decimal, ROUND_HALF_UP

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.admin.main import is_admin
from bot.services.db import db
from bot.services.admin_queue import allow_queue_action
from bot.services.db.wallet_funding_repository import WalletFunding
from bot.services.procurement import READY_STAGE, needs_procurement, publish_procurement_progress
from bot.services.wallet_funding import parse_units
from bot.utils.helpers import safe_edit_message
from bot.utils.tx_validator import validate_tx_hash

router = Router()

STEPS = {
    1: ("rub_paid", 2, "Сколько рублей потрачено на покупку USDT?"),
    2: ("usdt_received", 6, "Сколько USDT получено?"),
    3: ("usdt_units", 6, "Сколько USDT фактически потрачено на покупку {coin}, включая комиссию в USDT?"),
    4: ("bought_units", 8, "Сколько {coin} получено после торговой комиссии?"),
    5: ("bybit_debit", 8, "Сколько {coin} всего списано с Bybit, включая комиссию вывода?"),
    6: ("bybit_fee", 8, "Какая комиссия вывода с Bybit в {coin}?"),
    7: ("kucoin_credit", 8, "После поступления введите фактически зачисленную на KuCoin сумму в {coin}."),
    8: ("kucoin_debit", 8, "Сколько {coin} всего списано с KuCoin, включая комиссию?"),
    9: ("kucoin_fee", 8, "Какая комиссия перевода с KuCoin в {coin}?"),
    10: ("wallet_credit", 8, "После подтверждения сети введите фактическое поступление на кошелёк бота в {coin}."),
}


class ProcurementEntry(StatesGroup):
    entering = State()


def _funding(order, draft):
    rub = (Decimal(draft["rub_paid"]) * draft["usdt_units"] / draft["usdt_received"]).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP,
    )
    return WalletFunding(
        draft["wallet_id"], order.crypto_type, int(rub), draft["usdt_units"],
        draft["bought_units"], draft["bybit_debit"], draft["kucoin_credit"],
        draft["kucoin_debit"], draft["wallet_credit"], draft["tx_hash"],
    )


async def _show(message, state, order, progress, *, edit=False):
    stage = progress["stage"]
    keyboard = InlineKeyboardBuilder()
    await state.clear()
    if stage == 0:
        prompt = "Проверьте фактическое поступление рублей на платёжные реквизиты."
        keyboard.button(text="Баланс проверен · оплата получена", callback_data=f"procure_step_{order.id}_0")
    elif stage == 1 and await db.wallet_fundings.get_order_cost(order.id):
        prompt = "К заявке уже привязана закупка. Проверьте поступление на кошелёк бота."
        keyboard.button(text="Подтвердить зачисление из журнала", callback_data=f"procure_step_{order.id}_1")
    elif stage in STEPS or stage == 12:
        prompt = STEPS[stage][2].format(coin=order.crypto_type) if stage in STEPS else (
            "Введите хеш поступления на кошелёк бота."
        )
        await state.set_state(ProcurementEntry.entering)
        await state.update_data(procurement_id=order.id, procurement_stage=stage)
        if stage == 1:
            keyboard.button(text="Записать готовую закупку", callback_data=f"funding_new_order_{order.id}")
    elif stage == 11:
        prompt = "Выберите кошелёк бота, на который поступила криптовалюта."
        for wallet in await db.get_all_wallets(crypto_type=order.crypto_type):
            if wallet.is_active:
                keyboard.button(text=f"Кошелёк #{wallet.id} · …{wallet.address[-8:]}",
                                callback_data=f"procure_wallet_{order.id}_{wallet.id}")
    elif stage == 13:
        funding = _funding(order, progress["draft"])
        coin = order.crypto_type
        prompt = (
            f"Зачислено: {Decimal(funding.wallet_credit).scaleb(-8):.8f} {coin}\n"
            f"Комиссия Bybit: {Decimal(funding.bybit_debit - funding.kucoin_credit).scaleb(-8):.8f} {coin}\n"
            f"Комиссия KuCoin: {Decimal(funding.kucoin_debit - funding.wallet_credit).scaleb(-8):.8f} {coin}\n"
            f"Себестоимость зачисления: {Decimal(funding.credited_cost).scaleb(-2):.2f} ₽"
        )
        keyboard.button(text="Подтвердить зачисление", callback_data=f"procure_step_{order.id}_13")
    else:
        prompt = "Зачисление подтверждено. Можно перейти к выплате клиенту."
        cost = await db.wallet_fundings.get_order_cost(order.id)
        if cost:
            _, coin_cost, network_cost, rewards = cost
            estimated = order.amount_rub - (coin_cost + network_cost) / 100 - rewards
            prompt += f"\nРасчётный остаток по заявке: {estimated:,.2f} ₽"
            if estimated < 0:
                prompt += "\n⚠️ По этому расчёту заявка убыточна."
        keyboard.button(text="Перейти к отправке", callback_data=f"admin_approve_{order.id}")
        keyboard.button(text="Себестоимость и результат", callback_data=f"funding_for_order_{order.id}")
    if 1 < stage < READY_STAGE:
        keyboard.button(text="Назад", callback_data=f"procure_back_{order.id}_{stage}")
    keyboard.adjust(1)
    title = f"Закупка · заявка #{order.public_order_number or order.id}"
    if edit:
        await safe_edit_message(message, f"{title}\n\n{prompt}", reply_markup=keyboard.as_markup())
    else:
        await message.answer(f"{title}\n\n{prompt}", reply_markup=keyboard.as_markup())


@router.callback_query(F.data.regexp(r"^procure_(open_[0-9]+|(step|wallet|back|take)_[0-9]+_[0-9]+)$"))
async def procurement_action(callback: CallbackQuery, state: FSMContext):
    admin_id = callback.from_user.id
    if not await is_admin(admin_id):
        await callback.answer("Нет доступа.", show_alert=True)
        return
    _, action, identifier, *parameter = callback.data.split("_")
    order = await db.get_order(int(identifier))
    if not order or not needs_procurement(order) or order.status != "paid":
        await callback.answer("Закупка сейчас недоступна.", show_alert=True)
        return

    if not await allow_queue_action(callback, db, order.id, "review"):
        return

    if action == "open":
        await db.procurements.start(order.id, admin_id)
    progress = await db.procurements.get(order.id)
    if not progress:
        await callback.answer("Откройте закупку из заявки.", show_alert=True)
        return
    stage = progress["stage"]
    draft = progress["draft"]
    old_owner = progress["operator_id"]
    if action == "take" and int(parameter[0]) == old_owner and stage < READY_STAGE:
        if await db.procurements.take(order.id, admin_id, old_owner, stage):
            progress["operator_id"] = admin_id
    if progress["operator_id"] != admin_id and stage < READY_STAGE:
        await callback.answer()
        keyboard = InlineKeyboardBuilder()
        keyboard.button(text="Взять закупку в работу", callback_data=f"procure_take_{order.id}_{old_owner}")
        await callback.message.answer(f"Закупку ведёт администратор {old_owner}.",
                                      reply_markup=keyboard.as_markup())
        return

    try:
        if action == "back" and 1 < stage < READY_STAGE and int(parameter[0]) == stage:
            if not await db.procurements.retreat(order.id, admin_id, stage):
                raise ValueError("Этап уже изменился. Откройте закупку снова.")
        elif action == "wallet" and stage == 11:
            wallet_id = int(parameter[0])
            wallets = await db.get_all_wallets(crypto_type=order.crypto_type)
            if not any(wallet.id == wallet_id and wallet.is_active for wallet in wallets):
                raise ValueError("Выберите активный кошелёк нужной валюты.")
            draft["wallet_id"] = wallet_id
            if not await db.procurements.advance(order.id, admin_id, stage, draft):
                raise ValueError("Этап уже изменился. Откройте закупку снова.")
        elif action == "step" and int(parameter[0]) == stage:
            if stage == 0:
                if not await db.procurements.advance(order.id, admin_id, stage, draft):
                    raise ValueError("Этап уже изменился. Откройте закупку снова.")
            elif stage == 1:
                if not await db.procurements.confirm_linked_funding(order.id, admin_id, READY_STAGE):
                    raise ValueError("Закупка или статус заявки изменились.")
            elif stage == 13:
                result = await db.wallet_fundings.record(
                    _funding(order, draft), admin_id, order_id=order.id, expected_procurement_stage=stage,
                )
                if result is None:
                    raise ValueError("Зачисление с таким хешем уже учтено или кошелёк недоступен.")
    except ValueError as error:
        await callback.answer(str(error), show_alert=True)
        return

    await callback.answer()
    current = await db.procurements.get(order.id)
    await _show(callback.message, state, order, current, edit=action not in {"open", "take"})
    await publish_procurement_progress(db, callback.bot, order.id)


def _read_amount(stage, text, draft):
    key, decimals, _ = STEPS[stage]
    number = parse_units(text, decimals, allow_zero=stage in {6, 9})
    limits = {3: "usdt_received", 5: "bought_units", 8: "kucoin_credit"}
    fee_debits = {6: "bybit_debit", 9: "kucoin_debit"}
    if stage in limits and number > draft[limits[stage]]:
        raise ValueError("Сумма превышает доступный остаток предыдущего этапа.")
    if stage in fee_debits and number >= draft[fee_debits[stage]]:
        raise ValueError("Комиссия должна быть меньше суммы списания.")
    if stage in {7, 10}:
        debit, fee = ("bybit_debit", "bybit_fee") if stage == 7 else ("kucoin_debit", "kucoin_fee")
        expected = draft[debit] - draft[fee]
        if number != expected:
            raise ValueError(f"Ожидалось {Decimal(expected).scaleb(-8):.8f}. Проверьте сумму и комиссию перевода.")
    draft[key] = number


@router.message(ProcurementEntry.entering, F.text, ~F.text.startswith("/"))
async def procurement_input(message: Message, state: FSMContext):
    admin_id = message.from_user.id
    if not await is_admin(admin_id):
        await state.clear()
        return
    context = await state.get_data()
    order_id = context["procurement_id"]
    stage = context["procurement_stage"]
    order = await db.get_order(order_id)
    progress = await db.procurements.get(order_id)
    if not order or order.status != "paid" or not progress or (
        progress["stage"], progress["operator_id"]
    ) != (stage, admin_id):
        await state.clear()
        await message.answer("Этап изменился. Откройте закупку из карточки заявки.")
        return
    draft = progress["draft"]
    try:
        if stage == 12:
            tx_hash = message.text.strip().lower()
            valid, reason = validate_tx_hash(order.crypto_type, tx_hash)
            if not valid:
                raise ValueError(reason)
            draft["tx_hash"] = tx_hash
        else:
            _read_amount(stage, message.text, draft)
        if not await db.procurements.advance(order_id, admin_id, stage, draft):
            raise ValueError("Этап изменился. Откройте закупку из карточки заявки.")
    except ValueError as error:
        await message.answer(str(error))
        return
    await _show(message, state, order, await db.procurements.get(order_id))
    await publish_procurement_progress(db, message.bot, order_id)
