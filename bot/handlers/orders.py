"""История заявок и карточка обмена."""

import logging
import asyncio
import hashlib
from datetime import datetime, timedelta, timezone
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import BufferedInputFile
from bot.utils.panel import Panel, current, panel_lock, button
from bot.services.expire_service import ExpireService
from .p2p import _get_explorer_url

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message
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
    rubles = f"{order.amount_rub:,.2f}".rstrip("0").rstrip(".").replace(",", " ") + " ₽"
    coins = f"{order.amount_crypto:.8f}".rstrip("0").rstrip(".")
    crypto = f"{coins} {escape_html(order.crypto_type)}"
    return (crypto, rubles) if order.order_type == "p2p_sell" else (rubles, crypto)


async def _order_history(user_id: int, scope="all", page=0):
    kb = InlineKeyboardBuilder()
    orders = await db.get_user_orders(user_id, limit=6, offset=page * 5, scope=scope)
    panel = current.get()
    if panel:
        panel.data["list"] = [scope, page]
    titles = {"all": "Все", "active": "Активные", "closed": "История"}
    kb.row(
        *(button(("• " if key == scope else "") + title, f"list:{key}:0") for key, title in titles.items())
    )
    positions = await db.admin_queue.positions(user_id)
    for order in orders[:5]:
        number = order.public_order_number or order.id
        amount = f"{order.amount_rub:,.2f}".rstrip("0").rstrip(".").replace(",", " ")
        pos = positions.get(order.id)
        status = f"Очередь {pos}" if pos else _ORDER_STATUSES.get(order.status, order.status)
        kb.row(
            button(
                f"№{number} · {amount} ₽ · {order.crypto_type} · {status}", f"user_order_details_{order.id}"
            )
        )
    nav = []
    if page:
        nav.append(button("‹ Назад", f"list:{scope}:{page - 1}"))
    if len(orders) > 5:
        nav.append(button("Далее ›", f"list:{scope}:{page + 1}"))
    if nav:
        kb.row(*nav)
    kb.row(button("⌂ Главное меню", "user_back_main"))
    text = f"<b>Мои заявки · {titles[scope]}</b>\n\n"
    text += f"Страница {page + 1}. Выбери заявку для подробностей." if orders else "Здесь пока нет заявок."
    return text, kb.as_markup()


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

    scene, text, markup = await detail_screen(order)
    panel = current.get()
    if panel:
        await draw_order(panel, order, scene, text, markup)
    else:
        await replace_card(callback.message, scene, text, reply_markup=markup)
    await callback.answer()


async def seconds_left(order):
    deadline = None
    if order.reserve_until:
        deadline = datetime.fromisoformat(order.reserve_until)
    elif order.created_at:
        ttl = await ExpireService(db).get_ttl_hours()
        deadline = datetime.fromisoformat(order.created_at) + timedelta(hours=ttl)
    left = None
    if deadline:
        if not deadline.tzinfo:
            deadline = deadline.replace(tzinfo=timezone.utc)
        left = int((deadline - datetime.now(timezone.utc)).total_seconds())
    return left


async def detail_screen(order):
    number = order.public_order_number or order.id
    debit, credit = _order_amounts(order)
    status = _ORDER_STATUSES.get(order.status, "Статус уточняется")
    progress = (
        await db.procurements.get(order.id)
        if needs_procurement(order) and order.status in {"paid", "processing"}
        else None
    )
    if progress:
        status = "В работе"
    lines = [
        f"<b>Заявка #{number}</b> · {status}",
        "",
        f"Отдашь  <b>{debit}</b>",
        f"Получишь  <b>{credit}</b>",
    ]
    if order.status in ("pending", "paid", "processing"):
        if getattr(order, "network", None):
            lines.append(f"Сеть · {escape_html(order.network)}")
        if order.order_type != "p2p_sell" and getattr(order, "crypto_address", None):
            lines.append(f"Кошелёк получателя\n<code>{escape_html(order.crypto_address)}</code>")
        if order.order_type == "shop" and order.fulfillment_mode != "express":
            lines.append("Исполнение · Под закупку")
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

    kb = InlineKeyboardBuilder()
    scene = "orders"
    if order.status == "pending":
        left = await seconds_left(order)
        if left is not None:
            lines.append(
                f"Осталось · {(left + 59) // 60} мин" if left > 0 else "Срок истёк. Не переводи средства."
            )
        details = getattr(order, "manual_payment_details", None)
        if left is None or left > 0:
            if details:
                lines += ["", "Реквизиты заявки", f"<code>{escape_html(details)}</code>"]
                scene = "pay"
                if order.order_type == "p2p_sell":
                    lines.append("После перевода укажи хеш транзакции.")
                    kb.button(text="Ввести хеш", callback_data=f"p2p_client_confirm_tx_{order.id}")
                else:
                    lines.append("После оплаты прикрепи PDF из банка.")
                    kb.button(text="Прикрепить чек", callback_data=f"upload_receipt_{order.id}")
            else:
                lines.append("Дождись реквизитов от оператора. До их получения ничего не переводи.")
            kb.button(text="Отменить заявку", callback_data=f"grand_cancel_info_{order.id}")
    elif order.status == "completed":
        if order.order_type in {"shop", "p2p_buy"}:
            scene = "done"
        if await db.desk.rows("SELECT 1 FROM loyalty_events WHERE order_id=? AND ticket=1", (order.id,)):
            lines.append("🎟 За этот обмен начислен билет на колесо.")
            kb.button(text="Мои бонусы", callback_data="user_bonus")
        kb.button(text="Повторить обмен", callback_data=f"repeat:{order.id}")
        kb.button(text="Скачать квитанцию", callback_data=f"slip:{order.id}")
    elif order.status == "paid" and not progress:
        scene = "wait"
    if validate_tx_hash(order.crypto_type, order.tx_hash)[0]:
        url = _get_explorer_url(order.crypto_type, order.tx_hash)
        if url:
            kb.button(text="Проверить транзакцию", url=url)
    if order.status in ("pending", "paid", "processing"):
        kb.button(text="Обновить статус", callback_data=f"user_order_details_{order.id}")
    kb.button(text="🦊 Что дальше?", callback_data=f"fox:order:{order.id}")
    kb.button(text="Поддержка", callback_data="grand_help")
    kb.button(text="‹ К списку заявок", callback_data="list:return")
    return scene, "\n".join(lines), kb.adjust(1).as_markup()


async def draw_order(panel, order, scene, text, markup, *, automatic=False):
    signature = hashlib.sha256((text + markup.model_dump_json()).encode()).hexdigest()
    if automatic and panel.data.get("order_focus") == signature:
        return
    if order.status in ("pending", "paid", "processing"):
        panel.watch = order.id
        panel.data["order_focus"] = signature
    await panel.draw(scene, text, markup)


@router.callback_query(F.data.regexp(r"^slip:[0-9]+$"))
async def receipt_file(callback: CallbackQuery):
    order = await db.get_order(int(callback.data.split(":")[1]))
    if (
        not order
        or order.user_id != callback.from_user.id
        or order.status != "completed"
        or callback.message.chat.type != "private"
    ):
        return await callback.answer("Квитанция недоступна.")
    number = order.public_order_number or order.id
    debit, credit = _order_amounts(order)
    slip = (
        f"Grand715 · Информационная квитанция №{number}\n"
        f"Завершено {order.completed_at or '—'} UTC\nОбмен {debit} → {credit}\n"
        f"Хеш {order.tx_hash or '—'}\nНе является кассовым чеком."
    )
    await callback.message.answer_document(
        BufferedInputFile(slip.encode(), filename=f"Grand715-{number}.txt")
    )
    await callback.answer()


@router.callback_query(F.data.regexp(r"^list:((all|active|closed):[0-9]{1,6}|return)$"))
@router.callback_query(F.data == "user_order_history")
async def back_to_order_history(callback: CallbackQuery):
    if callback.message.chat.type != "private":
        return await callback.answer("Заявки доступны в личном чате с ботом.", show_alert=True)
    scope, page = "all", 0
    if callback.data == "list:return" and current.get():
        scope, page = current.get().data.get("list", ["all", 0])
    elif callback.data.startswith("list:"):
        _, scope, page = callback.data.split(":")
    text, markup = await _order_history(callback.from_user.id, scope, int(page))
    await replace_card(callback.message, "orders", text, reply_markup=markup)
    await callback.answer()


async def refresh_order(bot, uid, order_id):
    async with panel_lock(bot.id, uid):
        panel = await Panel.load(bot, uid, db.clients)
        if panel.data.get("watch") != order_id:
            return
        order = await db.get_order(order_id)
        if not order or order.user_id != uid:
            panel.data["watch"] = None
            await panel.save()
            return
        try:
            await draw_order(panel, order, *await detail_screen(order), automatic=True)
        except TelegramForbiddenError:
            panel.data["watch"] = None
            await panel.save()


async def refresh_orders(bot):
    while True:
        await asyncio.sleep(20)
        try:
            watches = await db.clients.watches(bot.id)
        except Exception:
            logger.exception("Could not read active order cards")
            continue
        for uid, order_id in watches:
            try:
                await refresh_order(bot, uid, order_id)
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after)
            except Exception:
                logger.exception("Could not refresh order card %s", order_id)
