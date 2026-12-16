# bot/handlers/exchange.py
"""
Обновлённая версия файла exchange.py с использованием модульной системы создания заявки.
"""

import logging
import os
import secrets
from aiogram import Router, F, Bot
from aiogram.types import Message, CallbackQuery
from aiogram.filters import Command, BaseFilter
from aiogram.fsm.context import FSMContext
from aiogram.utils.keyboard import InlineKeyboardBuilder

from bot.utils.panel import current
from bot.utils.cards import card, replace_card
from bot.services.customer_queue import customer_queue_note
from bot.services.db import Database
from bot.services.payment_service import PaymentService
from bot.keyboards import order_info_keyboard, receipt_keyboard
from bot.keyboards.reply import MENU_BUTTON_TEXTS
from bot.order_creation.manager import OrderCreationManager
from bot.order_creation.exceptions import OrderCreationError
from bot.order_creation.states import ExchangeStates

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)
router = Router()

MAX_RECEIPT_SIZE_MB = 10
MAX_RECEIPT_SIZE_BYTES = MAX_RECEIPT_SIZE_MB * 1024 * 1024

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_RECEIPTS_DIR = os.path.join(_PROJECT_ROOT, "data", "receipts")
user_managers: dict[int, OrderCreationManager] = {}


class HasActiveManagerFilter(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        text = message.text
        return bool(
            text
            and not text.startswith("/")
            and text not in MENU_BUTTON_TEXTS
            and message.chat.type == "private"
            and message.from_user.id in user_managers
        )


class HasActiveManagerCallbackFilter(BaseFilter):
    async def __call__(self, callback: CallbackQuery) -> bool:
        data = callback.data or ""
        return callback.from_user.id in user_managers and (
            data
            in {
                "back_to_main",
                "back_to_crypto",
                "back_to_currency",
                "back_to_amount",
                "back_to_promo",
                "skip_promo_or_coupon",
                "promo_manual",
                "confirm_order_0",
                "cancel_order_0",
            }
            or data.startswith(
                (
                    "buy_",
                    "currency_rub_",
                    "currency_crypto_",
                    "amount_",
                    "custom_amount_",
                    "apply_coupon_",
                    "shop_buy_",
                )
            )
        )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    user_id = message.from_user.id
    if user_id in user_managers:
        del user_managers[user_id]
    await state.clear()
    from .start import show_home

    await show_home(message, message.from_user.first_name)


@router.callback_query(F.data == "cancel_order_creation")
async def cancel_order_creation(callback: CallbackQuery, state: FSMContext):
    user_id = callback.from_user.id
    if user_id in user_managers:
        del user_managers[user_id]
    await state.clear()
    from .start import show_home

    await show_home(callback.message, callback.from_user.first_name, edit=True)
    await callback.answer()


@router.callback_query(F.data.regexp(r"^grand_(cancel|keep)_(receipt|info)_[1-9][0-9]*$"))
async def confirm_cancel_menu(callback: CallbackQuery, db: Database):
    """Only switch buttons. The existing cancellation handler rechecks owner and status."""
    _, action, source, raw_id = callback.data.split("_")
    order_id = int(raw_id)
    order = await db.get_order(order_id)
    if not order or order.user_id != callback.from_user.id or order.status != "pending":
        await callback.answer("Заявка недоступна для отмены.", show_alert=True)
        return
    if action == "keep":
        if current.get():
            from .orders import detail_screen, draw_order

            await draw_order(current.get(), order, *await detail_screen(order))
            return await callback.answer()
        markup = receipt_keyboard(order_id) if source == "receipt" else order_info_keyboard(order_id)
        await callback.answer()
    else:
        keyboard = InlineKeyboardBuilder()
        keyboard.button(text="Оставить заявку", callback_data=f"grand_keep_{source}_{order_id}")
        keyboard.button(text="💬 Поддержка", callback_data="grand_help")
        keyboard.button(text="Да, отменить заявку", callback_data=f"cancel_order_{order_id}")
        markup = keyboard.adjust(1).as_markup()
        await callback.answer(
            "Отменить заявку? Если деньги уже отправлены, сохрани заявку и напиши в поддержку.",
            show_alert=True,
        )
    if current.get() and current.get().data.get("message") == callback.message.message_id:
        await current.get().change_buttons(markup)
    else:
        await callback.message.edit_reply_markup(reply_markup=markup)


@router.callback_query(F.data.regexp(r"^cancel_order_[1-9][0-9]*$"))
async def cancel_existing_order(callback: CallbackQuery, db: Database):
    order_id = int(callback.data.rsplit("_", 1)[1])
    order = await db.get_order(order_id)
    if order is None or order.user_id != callback.from_user.id:
        await callback.answer("Заявка не найдена.", show_alert=True)
        return
    if not await db.orders.update_order_status(order_id, "cancelled", expected_status="pending"):
        await callback.answer("Заявка уже на проверке или закрыта.", show_alert=True)
        return
    await replace_card(
        callback.message, "orders", "Заявка отменена. Если деньги уже отправлены, обратись в поддержку."
    )
    await callback.answer()


@router.callback_query(F.data.startswith("upload_receipt_"))
async def process_upload_receipt(callback: CallbackQuery, state: FSMContext, db: Database):
    user_id = callback.from_user.id
    order_id = int(callback.data.split("_")[2])
    order = await db.get_order(order_id)
    if order is None or order.user_id != user_id:
        await callback.answer("❌ Заявка не найдена.", show_alert=True)
        return
    if order.order_type == "p2p_sell" or order.status != "pending":
        await callback.answer(
            f"ℹ️ Чек по заявке #{order.public_order_number or order.id} уже принят.", show_alert=True
        )
        return
    await state.update_data(order_id=order_id)
    await state.set_state(ExchangeStates.uploading_receipt)
    await card(
        callback.message,
        "pay",
        "📎 Прикрепи чек из банка в формате PDF. Проверь, что сумма совпадает с заявкой.",
    )
    await callback.answer()


@router.message(ExchangeStates.uploading_receipt, F.document)
async def process_receipt_document(
    message: Message, state: FSMContext, bot: Bot, db: Database, payment_service: PaymentService
):
    user_id = message.from_user.id
    document = message.document
    if document.mime_type != "application/pdf":
        await card(message, "pay", "❌ Только PDF.")
        return
    if document.file_size is not None and document.file_size > MAX_RECEIPT_SIZE_BYTES:
        await card(message, "pay", f"❌ Файл слишком большой. Максимум {MAX_RECEIPT_SIZE_MB} МБ.")
        return
    data = await state.get_data()
    order_id = data.get("order_id")
    if not order_id:
        await card(message, "pay", "❌ Ошибка.")
        await state.clear()
        return
    order = await db.get_order(order_id)
    if order is None or order.user_id != user_id:
        await card(message, "pay", "❌ Заявка не найдена.")
        await state.clear()
        return
    display_number = order.public_order_number if order.public_order_number else order.id
    if order.order_type == "p2p_sell" or order.status != "pending":
        await card(message, "pay", f"ℹ️ По заявке #{display_number} чек уже принят.")
        await state.clear()
        return
    file_path = None
    try:
        file = await bot.get_file(document.file_id)
        os.makedirs(_RECEIPTS_DIR, exist_ok=True)
        file_path = os.path.join(_RECEIPTS_DIR, f"receipt_{order_id}_{secrets.token_hex(16)}.pdf")
        await bot.download_file(file.file_path, file_path)
        with open(file_path, "rb") as receipt:
            valid = (
                receipt.read(5) == b"%PDF-" and os.fstat(receipt.fileno()).st_size <= MAX_RECEIPT_SIZE_BYTES
            )
        if not valid:
            os.unlink(file_path)
            return await card(message, "pay", "Не удалось распознать PDF. Прикрепи чек из банка.")
    except Exception as e:
        if file_path and os.path.isfile(file_path):
            os.unlink(file_path)
        logger.error("Ошибка скачивания чека (%s)", type(e).__name__)
        await card(message, "pay", "❌ Не удалось сохранить файл.")
        return
    accepted = await payment_service.save_receipt(order_id, file_path)
    if not accepted:
        os.unlink(file_path)
        await card(
            message,
            "pay",
            f"Чек по заявке #{display_number} не принят: заявка уже на проверке или истёк срок. Если деньги уже отправлены, обратись в поддержку.",
        )
        await state.clear()
        return
    queue_note = await customer_queue_note(db, user_id, order_id)
    if current.get():
        current.get().watch = order_id
    await card(
        message,
        "wait",
        f"✅ Чек получен! Заявка #{display_number} на проверке.{queue_note}",
        reply_markup=order_info_keyboard(order_id, pending=False),
    )
    await state.clear()


@router.message(ExchangeStates.uploading_receipt)
async def process_invalid_receipt(message: Message, state: FSMContext):
    await card(message, "pay", "❌ Пожалуйста, отправь PDF-файл с чеком.")


@router.message(F.text.in_({"💰 Купить криптовалюту", "Купить BTC", "Купить LTC"}))
async def buy_crypto(message: Message, state: FSMContext, **services):
    coin = {"Купить BTC": "BTC", "Купить LTC": "LTC"}.get(message.text)
    await start_shop_purchase(message, state, services, coin)


async def start_shop_purchase(message: Message, state: FSMContext, services, coin: str | None):
    await state.clear()
    user_id = message.from_user.id
    manager = OrderCreationManager(state, user_id, message.from_user.username)
    user_managers[user_id] = manager
    await manager.start(message, services, coin=coin)
    if coin:
        await services["db"].users.record_acquisition_step(user_id, "direction")


@router.message(HasActiveManagerFilter())
async def handle_order_message(message: Message, **services):
    user_id = message.from_user.id
    manager = user_managers.get(user_id)
    if not manager:
        return
    try:
        completed = await manager.handle_message(message, services)
        if completed:
            if user_managers.get(user_id) is manager:
                user_managers.pop(user_id, None)
    except OrderCreationError as e:
        await card(message, "pay", f"❌ Ошибка: {e}")
        del user_managers[user_id]


@router.callback_query(HasActiveManagerCallbackFilter())
async def handle_order_callback(callback: CallbackQuery, **services):
    user_id = callback.from_user.id
    manager = user_managers.get(user_id)
    if not manager:
        return
    try:
        completed = await manager.handle_callback(callback, services)
        if completed:
            if user_managers.get(user_id) is manager:
                user_managers.pop(user_id, None)
    except OrderCreationError as e:
        await callback.answer(f"❌ Ошибка: {e}", show_alert=True)
        del user_managers[user_id]


@router.callback_query(F.data.startswith("shop_buy_"))
async def stale_shop_quote(callback: CallbackQuery):
    await callback.answer("Расчёт уже закрыт. Начни покупку заново.", show_alert=True)
