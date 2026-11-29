"""Customer-facing wording and notifications for standard purchase progress."""

import logging

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

logger = logging.getLogger(__name__)
READY_STAGE = 14


def needs_procurement(order) -> bool:
    return getattr(order, "order_type", None) in (None, "shop") and order.fulfillment_mode == "standard"


def customer_progress(stage: int) -> str:
    if stage == 0:
        return "Заявка принята в работу. Проверяем поступление оплаты."
    if stage < 5:
        return "Оплата подтверждена. Готовим криптовалюту для отправки."
    if stage < 10:
        return "Криптовалюта закуплена. Переводим её на кошелёк для выплаты."
    if stage < READY_STAGE:
        return "Криптовалюта отправлена на кошелёк для выплаты. Ждём подтверждения сети."
    return "Криптовалюта поступила на кошелёк для выплаты. Готовим отправку вам."


async def publish_procurement_progress(db, bot, order_id: int, *, notify: bool = False) -> None:
    order = await db.get_order(order_id)
    if not order or not needs_procurement(order):
        return
    progress = await db.procurements.get(order_id)
    if not progress:
        return
    if order.status == "completed":
        status = "Криптовалюта отправлена. Хеш транзакции доступен в карточке заявки."
    elif order.status == "cancelled":
        status = "Заявка закрыта. Если нужна помощь, обратитесь в поддержку."
    else:
        status = customer_progress(progress["stage"])

    text = f"<b>Обмен {order.crypto_type} · заявка #{order.public_order_number or order.id}</b>\n\n{status}"
    markup = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Открыть заявку", callback_data=f"user_order_status_{order.id}"),
    ]])
    try:
        if progress["customer_message_id"]:
            try:
                await bot.edit_message_text(text, chat_id=order.user_id, message_id=progress["customer_message_id"],
                                            reply_markup=markup, parse_mode="HTML")
            except TelegramBadRequest as error:
                if "message is not modified" in str(error):
                    return
            else:
                if notify:
                    await bot.send_message(order.user_id, f"Заявка #{order.public_order_number or order.id}\n{status}")
                return
        msg = await bot.send_message(order.user_id, text, reply_markup=markup, parse_mode="HTML")
        await db.procurements.remember_message(order.id, msg.message_id)
    except TelegramAPIError:
        logger.warning("Не удалось обновить карточку закупки для заявки %s", order_id, exc_info=True)
