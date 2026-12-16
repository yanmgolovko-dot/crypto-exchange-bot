"""Deliver only the active order to the admin team."""

import asyncio
from html import escape
import logging
from time import monotonic

from aiogram.exceptions import TelegramAPIError
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.config.settings import config

logger = logging.getLogger(__name__)


async def allow_queue_action(event, db, order_id: int, phase: str) -> bool:
    if await db.admin_queue.can_work(order_id, phase):
        return True
    warning = "Заявка ждёт своей очереди. Активная заявка доступна в меню «Заявки»."
    if hasattr(event, "data"):
        await event.answer(warning, show_alert=True)
    else:
        await event.answer(warning)
    return False


async def deliver_admin_queue(bot, db, retry_after):
    head = await db.admin_queue.current(activate=True)
    if not head:
        return
    job_id, order_id, phase, number, _ = head
    order = await db.get_order(order_id)
    if not order:
        return
    if phase == "details" and order.status != "pending":
        return
    if phase == "review" and order.status not in {"paid", "processing"}:
        return

    details_label = "Отправить адрес для крипты" if order.order_type == "p2p_sell" else "Отправить реквизиты"
    if phase == "details":
        title = details_label
    elif order.status == "processing":
        title = "Заявка в обработке"
    else:
        title = "Проверить поступление"
    text = (
        f"<b>Очередь · заявка #{number or order_id}</b>\n\n{title}\n"
        f"Пользователь: {escape(order.username or str(order.user_id))}\n"
        f"{order.amount_rub:,.2f} ₽ · {order.amount_crypto:.8f} {escape(order.crypto_type)}"
    )
    # Send a shortcut only. The full card rechecks role and order status on every open.
    keyboard = InlineKeyboardBuilder()
    keyboard.button(text="Открыть заявку", callback_data=f"admin_order_manage_{order_id}")
    markup = keyboard.as_markup()

    admins = set(config.ADMIN_IDS)
    admins.update(admin.user_id for admin in await db.admins.get_all_admins())
    delivered = await db.admin_queue.deliveries(job_id)
    for admin_id in sorted(admins - delivered):
        role,working,_=await db.desk.staff(admin_id, config.ADMIN_IDS)
        if not working or role not in {"owner","admin","operator"}:
            continue
        if retry_after.get(admin_id, 0) > monotonic():
            continue
        try:
            await bot.send_message(admin_id, text, reply_markup=markup, parse_mode="HTML")
        except TelegramAPIError:
            retry_after[admin_id] = monotonic() + 60
            logger.warning("Не удалось доставить заявку #%s админу %s", order_id, admin_id, exc_info=True)
        else:
            await db.admin_queue.mark_delivered(job_id, admin_id)
            retry_after.pop(admin_id, None)


async def run_admin_queue(bot, db):
    retry_after = {}
    while True:
        try:
            await deliver_admin_queue(bot, db, retry_after)
        except Exception:
            logger.exception("Ошибка доставки очереди заявок")
        await asyncio.sleep(3)
