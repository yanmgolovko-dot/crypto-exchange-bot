"""Customer-facing wording and notifications for standard purchase progress."""

import asyncio
import logging

from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.utils.tx_validator import validate_tx_hash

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


# Serialize updates for each order so simultaneous admin actions reuse the same card.
_CARD_LOCKS = tuple(asyncio.Lock() for _ in range(32))


async def publish_procurement_progress(db, bot, order_id: int) -> bool:
    async with _CARD_LOCKS[order_id % len(_CARD_LOCKS)]:
        order = await db.get_order(order_id)
        if not order or not needs_procurement(order):
            return False
        progress = await db.procurements.get(order_id)
        if not progress:
            return False

        completed = order.status == "completed"
        closed = order.status in {"cancelled", "expired"}
        stage = progress["stage"]
        text = f"<b>Обмен {order.crypto_type} · заявка #{order.public_order_number or order.id}</b>"
        if closed:
            text += "\n\nЗакрыта. Если нужна помощь, обратитесь в поддержку."
        else:
            total = READY_STAGE + 1
            filled = total if completed else stage
            bar = "━" * filled + "─" * (total - filled)
            phase = "Завершено" if completed else "В работе"
            text += f"\n\n<b>{phase}</b>\n<code>{bar}</code>"
            if completed:
                text += f"\n\nОтправлено <b>{order.amount_crypto:.8f} {order.crypto_type}</b>."
                if validate_tx_hash(order.crypto_type, order.tx_hash)[0]:
                    text += f"\n\nХеш транзакции\n<code>{order.tx_hash}</code>"
            else:
                # This is progress through the recorded steps, not a time estimate.
                text += f"\n\n{customer_progress(stage)}"

        markup = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="Открыть заявку", callback_data=f"user_order_status_{order.id}"),
        ]])
        try:
            if progress["customer_message_id"]:
                try:
                    await bot.edit_message_text(
                        text, chat_id=order.user_id, message_id=progress["customer_message_id"],
                        reply_markup=markup, parse_mode="HTML",
                    )
                    return True
                except TelegramBadRequest as error:
                    reason = str(error).lower()
                    if "message is not modified" in reason:
                        return True
                    if "message to edit not found" not in reason:
                        raise
            msg = await bot.send_message(order.user_id, text, reply_markup=markup, parse_mode="HTML")
            await db.procurements.remember_message(order.id, msg.message_id)
            return True
        except TelegramAPIError:
            logger.warning("Не удалось обновить карточку закупки для заявки %s", order_id, exc_info=True)
            return False
