"""История заявок и карточка обмена."""

import logging

from aiogram import F, Router
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.utils.cards import card, replace_card
from bot.services.db import db
from bot.services.customer_queue import queue_status_text
from bot.services.db.order_repository import Order
from bot.services.procurement import customer_progress, needs_procurement
from bot.utils.helpers import escape_html
from bot.utils.tx_validator import validate_tx_hash

logger = logging.getLogger(__name__)
router = Router()

_ORDER_STATUSES = {
    "pending": "Ожидает оплаты",
    "paid": "Оплата на проверке",
    "processing": "В обработке",
    "completed": "Завершена",
    "cancelled": "Отменена",
    "expired": "Срок истёк",
}


def _order_amounts(order: Order) -> tuple[str, str]:
    rubles = f"{order.amount_rub:,.0f} ₽".replace(",", " ")
    coins = f"{order.amount_crypto:.8f}".rstrip("0").rstrip(".")
    crypto = f"{coins} {escape_html(order.crypto_type)}"
    return (crypto, rubles) if order.order_type == "p2p_sell" else (rubles, crypto)


async def _order_history(user_id: int):
    keyboard = InlineKeyboardBuilder()
    orders = await db.get_user_orders(user_id, limit=10)
    if not orders:
        keyboard.button(text="Главное меню", callback_data="user_back_main")
        return "<b>Мои заявки</b>\n\nЗдесь появится твой первый обмен.", keyboard.as_markup()

    positions = await db.admin_queue.positions(user_id)
    lines = ["<b>Мои заявки</b>", "Открой заявку, чтобы посмотреть подробности.", ""]
    for order in orders:
        number = order.public_order_number or order.id
        debit, credit = _order_amounts(order)
        position = positions.get(order.id)
        status = f"В очереди №{position}" if position else _ORDER_STATUSES.get(order.status, "Статус уточняется")
        lines.append(f"<b>#{number}</b> · {debit} → {credit}\n{status}")
        keyboard.button(text=f"#{number} · {status}", callback_data=f"user_order_details_{order.id}")
    keyboard.adjust(2)
    keyboard.row(InlineKeyboardButton(text="Главное меню", callback_data="user_back_main"))
    return "\n".join(lines), keyboard.as_markup()


@router.message(F.text == "📋 Мои заявки")
async def my_orders(message: Message):
    if message.chat.type != "private":
        await message.answer("Заявки доступны в личном чате с ботом.")
        return
    try:
        text, keyboard = await _order_history(message.from_user.id)
    except Exception:
        logger.exception("Не удалось загрузить заявки пользователя %s", message.from_user.id)
        await message.answer("Не удалось загрузить заявки. Попробуй ещё раз.")
        return
    await card(message, "orders", text, reply_markup=keyboard, parse_mode="HTML")


@router.callback_query(F.data.regexp(r"^user_order_(details|status)_[0-9]+$"))
async def order_details(callback: CallbackQuery):
    order_id = int(callback.data.rsplit("_", 1)[1])
    order = await db.get_order(order_id)
    if callback.message.chat.type != "private" or order is None or order.user_id != callback.from_user.id:
        await callback.answer("Заявка не найдена.", show_alert=True)
        return

    number = order.public_order_number or order.id
    debit, credit = _order_amounts(order)
    status = _ORDER_STATUSES.get(order.status, "Статус уточняется")
    progress = await db.procurements.get(order.id) if needs_procurement(order) and order.status in {"paid", "processing"} else None
    if progress:
        status = "В работе"
    lines = [
        f"<b>Заявка #{number}</b> · {status}",
        "",
        f"Отдашь  <b>{debit}</b>",
        f"Получишь  <b>{credit}</b>",
    ]
    position = (await db.admin_queue.positions(order.user_id)).get(order.id)
    if position:
        lines.extend(["", queue_status_text(position)])
    if progress:
        lines.extend(["", customer_progress(progress["stage"])])
    if order.fulfillment_mode == "express":
        lines.append("Исполнение  Из резерва")
        if order.status == "pending" and order.reserve_until:
            lines.append(f"Оплата и чек до {order.reserve_until} UTC")
    if order.created_at:
        lines.append(f"Создана  {escape_html(order.created_at[:16].replace('T', ' '))} UTC")
    if validate_tx_hash(order.crypto_type, order.tx_hash)[0]:
        lines.extend(["", f"Хеш транзакции\n<code>{escape_html(order.tx_hash)}</code>"])

    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Обновить статус", callback_data=f"user_order_details_{order.id}")
    keyboard.button(text="К списку заявок", callback_data="user_order_history")
    text = "\n".join(lines)
    markup = keyboard.as_markup()
    scene = "orders"
    if order.status == "completed" and order.order_type in {"shop", "p2p_buy"}:
        scene = "done"
    elif order.status == "paid" and not progress:
        scene = "wait"
    if callback.data.startswith("user_order_status_"):
        await card(callback.message, scene, text, reply_markup=markup)
    else:
        await replace_card(callback.message, scene, text, reply_markup=markup)
    await callback.answer()


@router.callback_query(F.data == "user_order_history")
async def back_to_order_history(callback: CallbackQuery):
    if callback.message.chat.type != "private":
        await callback.answer("Заявки доступны в личном чате с ботом.", show_alert=True)
        return
    text, keyboard = await _order_history(callback.from_user.id)
    await replace_card(callback.message, "orders", text, reply_markup=keyboard, parse_mode="HTML")
    await callback.answer()
