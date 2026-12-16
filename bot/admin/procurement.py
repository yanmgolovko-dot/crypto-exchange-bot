"""Пошаговая закупка под оплаченную заявку."""

from decimal import Decimal, ROUND_HALF_UP
from html import escape

from aiogram import F, Router
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.admin.desk import Desk
from bot.admin.main import is_admin
from bot.admin.wallet_funding import funding_summary
from bot.services.db import db
from bot.services.admin_queue import allow_queue_action
from bot.services.db.wallet_funding_repository import WalletFunding
from bot.services.procurement import READY_STAGE, needs_procurement, publish_procurement_progress
from bot.services.wallet_funding import parse_net_funding, parse_units
from bot.utils.tx_validator import validate_tx_hash

router = Router()

STEPS = {
    1: ("rub_paid", 2, "Сколько рублей потрачено на USDT?"),
    2: ("usdt_received", 6, "Сколько USDT получено?"),
    3: ("usdt_units", 6, "Сколько всего USDT списано за покупку {coin}?"),
    4: ("bought_units", 8, "Сколько {coin} зачислено после покупки?"),
    5: ("bybit_debit", 8, "Сколько всего {coin} списано с Bybit при выводе?"),
    7: ("kucoin_credit", 8, "Сколько {coin} поступило на KuCoin?"),
    8: ("kucoin_debit", 8, "Сколько всего {coin} списано с KuCoin при выводе?"),
    10: ("wallet_credit", 8, "Сколько {coin} фактически поступило на кошелёк бота?"),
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
        draft["kucoin_debit"], draft["wallet_credit"], draft["tx_hash"], net_only=draft.get("net_only", False),
    )


async def _show(event, state, order, progress, *, error=None):
    stage = progress["stage"]
    panel = await Desk(event, state).load()
    rows = []
    entering = False
    if stage == 0:
        prompt = "Проверьте фактическое поступление рублей на платёжные реквизиты."
        rows.append([("Баланс проверен · оплата получена", f"=procure_step_{order.id}_0")])
    elif stage == 1 and await db.wallet_fundings.get_order_cost(order.id):
        prompt = "К заявке уже привязана закупка. Проверьте поступление на кошелёк бота."
        rows.append([("Подтвердить зачисление из журнала", f"=procure_step_{order.id}_1")])
    elif stage in STEPS or stage == 12:
        entering = True
        prompt = STEPS[stage][2].format(coin=order.crypto_type) if stage in STEPS else (
            "Введите хеш поступления на кошелёк бота."
        )
        if stage == 1:
            example = "10000 114,59 0,00258" if order.crypto_type == "BTC" else "10000 114,59 2,75"
            prompt = (
                "<b>Готовый откуп</b> · введите три числа через пробел\n"
                f"Расход в ₽ · потрачено USDT · на кошелёк поступило {order.crypto_type}\n"
                f"Например <code>{example}</code>\n"
                "Укажите итог за всю зачисленную партию. Удержания из перевода уже учтены.\n\n"
                "<b>По шагам</b> · для частичного перевода или разбивки по биржам "
                "введите только сумму покупки USDT в рублях."
            )
    elif stage == 11:
        prompt = "Выберите кошелёк бота, на который поступила криптовалюта."
        for wallet in await db.get_all_wallets(crypto_type=order.crypto_type):
            if wallet.is_active:
                rows.append([(f"Кошелёк #{wallet.id} · …{wallet.address[-8:]}",
                              f"=procure_wallet_{order.id}_{wallet.id}")])
    elif stage == 13:
        prompt = funding_summary(_funding(order, progress["draft"]))
        rows.append([("Подтвердить зачисление", f"=procure_step_{order.id}_13")])
    elif stage == READY_STAGE:
        prompt = "Зачисление подтверждено. Можно перейти к выплате клиенту."
        cost = await db.wallet_fundings.get_order_cost(order.id)
        if cost:
            _, coin_cost, network_cost, rewards = cost
            estimated = order.amount_rub - (coin_cost + network_cost) / 100 - rewards
            prompt += f"\nРасчётный остаток по заявке · {estimated:,.2f} ₽"
            if estimated < 0:
                prompt += "\n⚠️ По этому расчёту заявка убыточна."
        rows.append([("Себестоимость и результат", f"=funding_for_order_{order.id}")])
    else:
        prompt = "Этап изменился. Откройте закупку из заявки."
    if 1 < stage < READY_STAGE:
        rows.append([("Назад", f"=procure_back_{order.id}_{stage}")])
    rows.append([("К отправке" if stage == READY_STAGE else "‹ К заявке", f"o:{order.id}")])
    title = f"<b>Закупка · заявка №{order.public_order_number or order.id}</b>"
    if error:
        prompt = f"⚠️ {escape(str(error))}\n\n{prompt}"
    await panel.show(f"{title}\n\n{prompt}", rows)
    if entering:
        await state.set_data({"procurement_id": order.id, "procurement_stage": stage})
        await state.set_state(ProcurementEntry.entering)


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
    if current["stage"] in (6, 9) and current["operator_id"] == admin_id:
        await db.procurements.advance(order.id, admin_id, current["stage"], current["draft"])
        current = await db.procurements.get(order.id)
    await _show(callback, state, order, current)
    await publish_procurement_progress(db, callback.bot, order.id)


def _read_amount(stage, text, draft):
    if stage == 1:
        draft.clear()
        parts = text.split()
        if len(parts) == 3:
            values = parse_net_funding(text)
            values["rub_paid"] = values.pop("rub_kopecks")
            values["usdt_received"] = values["usdt_units"]
            draft.update(values)
            return
        if len(parts) > 1 and not all(len(part) == 3 and part.isdecimal() for part in parts[1:]):
            raise ValueError("Введите три числа либо одну сумму в рублях.")
    key, decimals, _ = STEPS[stage]
    number = parse_units(text, decimals)
    limits = {3: "usdt_received", 5: "bought_units", 7: "bybit_debit", 8: "kucoin_credit", 10: "kucoin_debit"}
    if stage in limits and number > draft[limits[stage]]:
        raise ValueError("Сумма превышает доступный остаток предыдущего этапа.")
    # Old drafts can still contain a manually entered fee. Only the two
    # actual amounts determine the difference in the confirmation screen.
    if stage in (7, 10):
        draft.pop("bybit_fee" if stage == 7 else "kucoin_fee", None)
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
    if not await allow_queue_action(message, db, order_id, "review"):
        return
    draft = progress["draft"]
    try:
        if stage in (6, 9):
            # Never interpret a pending answer to the old fee question as a credit.
            if await db.procurements.advance(order_id, admin_id, stage, draft):
                await _show(message, state, order, await db.procurements.get(order_id))
            return
        if stage == 12:
            tx_hash = message.text.strip().lower()
            valid, reason = validate_tx_hash(order.crypto_type, tx_hash)
            if not valid:
                raise ValueError(reason)
            draft["tx_hash"] = tx_hash
        else:
            _read_amount(stage, message.text, draft)
        if stage in (1, 10) and "wallet_credit" in draft:
            required = round(order.amount_crypto * 10**8) + round((order.network_fee_crypto or 0) * 10**8)
            if draft["wallet_credit"] < required:
                raise ValueError(f"Для заявки с отправкой нужно хотя бы {Decimal(required).scaleb(-8):.8f} {order.crypto_type}.")
        if not await db.procurements.advance(order_id, admin_id, stage, draft):
            await state.clear()
            return await message.answer("Этап изменился. Откройте закупку из карточки заявки.")
    except ValueError as error:
        await _show(message, state, order, progress, error=error)
        return
    await _show(message, state, order, await db.procurements.get(order_id))
    try:
        await message.delete()
    except TelegramAPIError:
        pass
    await publish_procurement_progress(db, message.bot, order_id)
