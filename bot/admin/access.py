"""Enforce staff permissions at dispatch, including old buttons and text prompts."""

import asyncio
import re
from weakref import WeakValueDictionary

from aiogram.types import CallbackQuery
from bot.config.settings import config
from bot.services.db import db
from bot.services.db.desk_repository import FULL

_locks = WeakValueDictionary()


def case_lock(kind, ref):
    return _locks.setdefault((kind, ref), asyncio.Lock())


async def deny(event, reason="Нет доступа к этому действию."):
    if isinstance(event, CallbackQuery):
        await event.answer(reason, show_alert=True)
    else:
        await event.answer(reason)


async def access(handler, event, data):
    msg = event.message if isinstance(event, CallbackQuery) else event
    uid = event.from_user.id
    if not msg or msg.chat.type != "private" or msg.chat.id != uid:
        return
    action = getattr(event, "data", "") or ""
    module = data["handler"].callback.__module__
    role, working, _ = await db.desk.staff(uid, config.ADMIN_IDS)
    if not role:
        if not action:
            await data["state"].clear()
        return await deny(event)
    # Desk actions are verified again against the current per-user button map.
    if module == "bot.admin.desk" or (module == "bot.admin.main" and action in ("", "admin_back_main")):
        return await handler(event, data)
    if role not in FULL or (module == "bot.admin.admins" and role != "owner"):
        if not action:
            await data["state"].clear()
        return await deny(event)
    if not working:
        return await deny(event, "Сначала откройте смену через /admin.")
    if (
        action.startswith(("admin_orders_clear", "admin_finance_reset", "admin_staff_payout_"))
        and role != "owner"
    ):
        return await deny(event)
    if action.startswith(("admin_approve_", "admin_reject_", "admin_ticket_close_")):
        return await deny(event, "Откройте актуальную карточку через /admin.")
    match = re.match(
        r"^(?:admin_(?:enter_payment_details|p2p_address|enter_tx_hash|request_receipt|msg)|procure_(?:open|step|wallet|back|take)|funding_(?:apply|new_order))_(\d+)",
        action,
    )
    oid = int(match[1]) if match else None
    if not action or action.startswith("funding_save_"):
        fields = await data["state"].get_data()
        prompt_keys = {
            "AdminStates:entering_manual_payment_details": "manual_order_id",
            "AdminStates:entering_p2p_wallet_address": "p2p_order_id",
            "AdminStates:waiting_tx_hash": "confirming_order_id",
            "AdminStates:sending_message_to_user": "msg_order_id",
        }
        key = prompt_keys.get(data["raw_state"])
        for key in [key] if key else ("procurement_id", "order_id"):
            if fields.get(key) and module in (
                "bot.admin.orders",
                "bot.admin.procurement",
                "bot.admin.wallet_funding",
            ):
                oid = fields[key]
                break
    if not oid:
        return await handler(event, data)
    async with case_lock("o", oid):
        assigned, hold, _ = await db.desk.case("o", oid)
        # Cashier can allocate the lot while an operator holds the paid order.
        funding = False
        if assigned and assigned != uid and module == "bot.admin.wallet_funding":
            other_role, _, _ = await db.desk.staff(assigned, config.ADMIN_IDS)
            order = await db.get_order(oid)
            funding = other_role == "operator" and order and order.status == "paid"
        if assigned and assigned != uid and not funding:
            return await deny(event, "Заявку ведёт другой сотрудник.")
        if hold and not (
            action.startswith("admin_msg_") or data["raw_state"] == "AdminStates:sending_message_to_user"
        ):
            return await deny(event, "По заявке открыт спор. Операция приостановлена.")
        if action.startswith(
            ("admin_request_receipt_", "admin_p2p_address_", "admin_enter_payment_details_")
        ) or (
            not action
            and data["raw_state"]
            in ("AdminStates:entering_manual_payment_details", "AdminStates:entering_p2p_wallet_address")
        ):
            order = await db.get_order(oid)
            if not order or order.status != "pending":
                return await deny(event, "Статус заявки уже изменился.")
            if action.startswith("admin_enter_payment_details_") and order.order_type == "p2p_sell":
                return await deny(event, "Для продажи нужен адрес кошелька.")
            if action.startswith("admin_request_receipt_"):
                if not order.manual_payment_details or order.order_type == "p2p_sell":
                    return await deny(event, "Запрос чека недоступен.")
            elif order.manual_payment_details:
                return await deny(event, "Реквизиты уже указаны. Откройте карточку заявки.")
        return await handler(event, data)
