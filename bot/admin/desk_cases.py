"""Case views, private notes and explicit, single-use payment decisions."""

import hashlib
from pathlib import Path
from aiogram.exceptions import TelegramAPIError
from aiogram.types import FSInputFile
from bot.config.settings import config
from bot.services.db import db
from bot.services.db.desk_repository import ACTIVE, FULL
from bot.services.procurement import READY_STAGE, needs_procurement
from bot.utils.panel import keyboard
from bot.utils.tx_validator import validate_tx_hash
from .access import case_lock, deny
from .desk import HOME, STATUS, amount, esc
from . import orders

ROOT = Path(__file__).resolve().parents[2]


def controls(d, kind, ref, case, active):
    assigned, hold, version = case
    rows = []
    key = f"{kind}:{ref}:{version}"
    if active and d.working:
        if assigned is None:
            rows.append([("Взять в работу", f"take:{key}")])
        elif assigned == d.uid or d.role == "owner" or (kind == "o" and d.full):
            rows.append([("Вернуть в очередь", f"release:{key}")])
        if assigned in (None, d.uid):
            rows.append([("Внутренняя заметка", f"note:{key}")])
    rows.extend(
        [
            [("История", f"log:{kind}:{ref}:0"), ("↻ Обновить", f"{kind}:{ref}")],
            [("‹ К списку", d.origin), HOME],
        ]
    )
    return rows


async def order_screen(d, order, case, info=""):
    assigned, hold, version = case
    i = order.id
    status = order.status
    active = status in ACTIVE
    seller = order.order_type == "p2p_sell"
    key = f"o:{i}:{version}"
    who = assigned or "свободно"
    title = {"p2p_buy": "P2P · Покупка", "p2p_sell": "P2P · Продажа"}.get(order.order_type, "На кошелёк")
    lines = [
        f"<b>№{order.public_order_number or i} · {title}</b>",
        f"{STATUS.get(status, status)} · {who}",
        f"{amount(order.amount_rub)} · {order.amount_crypto:.8f} {esc(order.crypto_type)}",
        f"Курс · {amount(order.rate)} · {esc(order.network or order.crypto_type)}",
        f"Клиент · {order.user_id} · @{esc(order.username)}",
        f"Создана · {order.created_at[:16]} UTC",
    ]
    if info:
        lines.insert(0, info)
    if hold:
        lines.append("<b>Спор открыт. Действия по оплате заблокированы.</b>")
    if order.fulfillment_mode == "express":
        lines.append(f"Из резерва · кошелёк №{order.reserve_wallet_id} · до {esc(order.reserve_until)} UTC")
    if order.paid_at:
        lines.append(f"На проверке с {order.paid_at[:16]} UTC")
    if d.full:
        if order.manual_payment_details:
            lines.append(f"Реквизиты заявки\n<code>{esc(order.manual_payment_details, 350)}</code>")
        lines.append(
            f"Получатель\n<code>{esc(order.user_payment_details if seller else order.crypto_address, 240)}</code>"
        )
    if order.tx_hash:
        lines.append(f"Хеш\n<code>{esc(order.tx_hash, 120)}</code>")
        if validate_tx_hash(order.crypto_type, order.tx_hash)[0]:
            link = orders.get_explorer_url(order.crypto_type, order.tx_hash)
            if link:
                lines.append(f'<a href="{link}">Проверить в сети</a>')
    rows = []
    if order.bank_receipt:
        rows.append([("Открыть чек", f"file:o:{i}")])
    can_edit = d.working and assigned in (None, d.uid)
    shop = order.order_type in (None, "shop") and order.crypto_type in ("BTC", "LTC")
    if shop and status in ("paid", "processing", "completed"):
        verified = await db.ops.rows(
            "SELECT verified_at FROM ops_receipts WHERE active=1 AND order_id=?", (i,)
        )
        if verified:
            lines.append(f"Касса · сверено вручную {verified[0][0][:16]} UTC")
        elif status == "paid" and not hold:
            lines.append("Касса · нет отдельной отметки банка")
            if d.full and d.working:
                rows.append([("Сверить поступление в банке", f"ops:bank:{i}")])
        if d.role == "owner":
            rows.append([("Расчёт прибыли", f"ops:deal:{i}")])
        if status == "paid" and not hold and d.role == "operator" and d.working and assigned == d.uid:
            try:
                await db.ops.operator_check(d.uid, order)
            except ValueError as exc:
                lines.append(esc(str(exc), 200))
            else:
                rows.append([("Проверить отправку", f"review:{key}:approve")])
    if active:
        head = await db.admin_queue.current()
        first = head and head[1] == i
        if not hold and head and not first:
            lines.append(f"Сейчас в очереди · №{head[3] or head[1]}")
        if can_edit and status == "paid":
            if hold and d.full:
                rows.append([("Снять спор с пояснением", f"resolve:{key}")])
            if not hold:
                rows.append([("Открыть спор", f"hold:{key}")])
        if d.full and can_edit and not hold:
            if status == "pending":
                if not order.manual_payment_details and first:
                    rows.append(
                        [
                            (
                                "Выдать адрес" if seller else "Выдать реквизиты",
                                f"=admin_p2p_address_{i}" if seller else f"=admin_enter_payment_details_{i}",
                            )
                        ]
                    )
                elif order.manual_payment_details and first and head[2] == "details":
                    lines.append(
                        "Доставка реквизитов не подтверждена. При повторе отправятся прежние данные."
                    )
                    rows.append([("Отправить повторно", f"retry:{key}")])
                elif order.manual_payment_details and not seller:
                    rows.append([("Запросить чек", f"=admin_request_receipt_{i}")])
            if first and status == "paid":
                progress = await db.procurements.get(i) if needs_procurement(order) else None
                if needs_procurement(order) and (not progress or progress["stage"] != READY_STAGE):
                    rows.append([("Проверить оплату и открыть закупку", f"=procure_open_{i}")])
                else:
                    rows.append([("Сверить и подтвердить", f"review:{key}:approve")])
                rows.append([("Отклонить…", f"review:{key}:reject")])
            if first and status == "processing":
                rows.append([("Ввести хеш", f"=admin_enter_tx_hash_{i}")])
        if d.full and can_edit:
            rows.append([("Написать клиенту", f"=admin_msg_{i}")])
    if d.full and order.order_type in (None, "shop"):
        if status == "completed":
            payout = await db.finance.get_staff_payout(i)
            if payout:
                lines.append(f"Учтена выплата сотруднику · {amount(payout[2])}")
            elif (
                d.role == "owner"
                and d.working
                and not await db.ops.rows("SELECT 1 FROM ops_runs WHERE order_id=?", (i,))
            ):
                rows.append([("Это перевод сотруднику, не продажа", f"=admin_staff_payout_{i}")])
        if status in ("paid", "processing", "completed") and not hold:
            rows.append([("Закупка и результат", f"=funding_for_order_{i}")])
    rows.append([("Карточка клиента", f"u:{order.user_id}")])
    rows += controls(d, "o", i, case, active)
    await d.show("\n".join(lines), rows)


async def ticket_screen(d, ticket, case, page=0, info=""):
    i = ticket.id
    assigned, _, version = case
    key = f"t:{i}:{version}"
    lines = [
        f"<b>Обращение №{i} · {STATUS[ticket.status]}</b>",
        f"Клиент · {ticket.user_id} · Ответственный · {assigned or 'свободно'}",
        f"Тема · {esc(ticket.subject)}",
    ]
    if info:
        lines.insert(0, info)
    # Older messages and long replies remain accessible, with files sent only on request.
    pages = []
    messages = await db.tickets.get_messages(i)
    latest = max((m.id for m in messages), default=0)
    for msg in reversed(messages):
        body = msg.message or "—"
        for offset in range(0, len(body), 580):
            pages.append((msg, body[offset : offset + 580]))
    rows = []
    if pages:
        page = min(page, len(pages) - 1)
        msg, body = pages[page]
        label = f"Сотрудник {msg.sender_id}" if msg.is_admin else "Клиент"
        lines.extend(["", f"<b>{label}</b> · {msg.created_at[:16]} UTC", esc(body, 580)])
        if msg.file_path:
            rows.append([("Открыть вложение", f"file:t:{i}:{msg.id}")])
        nav = []
        if page:
            nav.append(("‹ Новее", f"t:{i}:{page - 1}"))
        if page + 1 < len(pages):
            nav.append(("Далее ›", f"t:{i}:{page + 1}"))
        rows.append(nav)
    active = ticket.status == "open"
    if active and d.working and assigned in (None, d.uid):
        rows.extend(
            [
                [("Ответить", f"reply:{key}"), ("Запросить файл", f"request:{key}")],
                [("Закрыть обращение…", f"closing:{key}:{latest}")],
            ]
        )
    rows.append([("Карточка клиента", f"u:{ticket.user_id}")])
    await d.show("\n".join(lines), rows + controls(d, "t", i, case, active))


async def attachment(d, kind, item, parts):
    if kind == "o":
        root = ROOT / "data" / "receipts"
        path = item.bank_receipt
    else:
        root = ROOT / "bot" / "data" / "ticket_files"
        path = next(
            (m.file_path for m in await db.tickets.get_messages(item.id) if m.id == int(parts[0])), None
        )
    if not path or not Path(path).resolve().is_relative_to(root.resolve()) or not Path(path).is_file():
        return await d.show("Вложение недоступно.", [[("‹ Вернуться", f"{kind}:{item.id}")]])
    await d.bot.send_document(
        d.uid, FSInputFile(path), caption="Файл клиента · проверяйте данные по первоисточнику."
    )


async def review(d, order, version, decision, token, services):
    oid = order.id
    real = order.public_order_number or oid
    back = ("‹ К заявке", f"o:{oid}")
    operator = d.role == "operator" and decision == "approve"
    if (
        (not d.full and not operator)
        or order.status != "paid"
        or not await db.admin_queue.can_work(oid, "review")
    ):
        if token:
            await d.event.answer()
        return await d.show("Статус или очередь изменились. Решение не принято.", [[back]])
    if decision == "approve" and await db.get_setting("ops_stop", "0") == "1":
        if token:
            await d.event.answer()
        return await d.show("Владелец остановил выплаты.", [[back]])
    if operator:
        try:
            await db.ops.operator_check(d.uid, order)
        except ValueError as exc:
            if token:
                await d.event.answer()
            return await d.show(esc(str(exc), 200), [[back]])
    mode = await db.get_payment_mode()
    seller = order.order_type == "p2p_sell"
    auto = (
        order.fulfillment_mode == "express"
        or mode == "auto"
        or (order.crypto_type == "LTC" and not needs_procurement(order))
    )
    fingerprint = hashlib.sha256(repr((order, mode, version, decision)).encode()).hexdigest()
    if not token:
        if operator:
            title = (
                "Поступление сверено в кассе. Сверьте адрес, сеть и сумму. Подтверждение запустит отправку."
            )
            label = "Подтверждаю отправку"
        elif decision == "reject":
            title = "Отклонить заявку и уведомить клиента об отсутствии подтверждения оплаты?"
            label = "Да, отклонить"
        elif seller:
            title = (
                "Сверьте поступление в сети и фактическую выплату рублей. Бот только отметит её выполненной."
            )
            label = "Рубли уже выплачены"
        elif auto:
            title = "Сверьте зачисление в банке. Подтверждение запустит отправку криптовалюты."
            label = "Оплата получена · отправить"
        else:
            title = "Сверьте зачисление в банке. Заявка перейдёт к ручной отправке."
            label = "Оплата получена · продолжить"
        target = order.user_payment_details if seller else order.crypto_address
        text = (
            f"<b>Решение по заявке №{real}</b>\n\n{amount(order.amount_rub)} · {order.amount_crypto:.8f} {esc(order.crypto_type)}"
            f"\nПолучатель\n<code>{esc(target, 250)}</code>\n\n{title}\nЧек сам по себе не подтверждает зачисление."
        )
        return await d.show(text, [[(label, f"commit:o:{oid}:{version}:{decision}:{fingerprint}")], [back]])
    if token != fingerprint:
        return await deny(d.event, "Данные изменились. Сверьте заявку заново.")
    await db.desk.save_panel(d.bot.id, d.uid, d.mid, {}, d.origin)
    await db.desk.log(
        d.uid, "o", oid, "Запрос отклонения" if decision == "reject" else "Запрос подтверждения"
    )
    cb = d.event.model_copy(update={"data": f"admin_{decision}_{oid}"}).as_(d.bot)
    service = services["admin_order_service"]
    try:
        if operator:
            await d.event.answer()
            result = await service.approve_order_auto(oid, d.uid, d.bot, as_operator=True)
            updated = await db.get_order(oid)
            note = "Транзакция отправлена." if result["success"] else esc(result.get("error"), 200)
            await order_screen(d, updated, await db.desk.case("o", oid), note)
        elif decision == "approve":
            await orders.admin_approve_order(cb, d.state, d.bot, service)
        else:
            await orders.admin_reject_order(cb, d.bot, service)
    finally:
        updated = await db.get_order(oid)
        if updated:
            await db.desk.log(d.uid, "o", oid, "Статус · " + STATUS.get(updated.status, updated.status))
            if updated.status == "paid" and not operator:
                await order_screen(
                    d, updated, await db.desk.case("o", oid), "Статус не изменился. Проверьте результат."
                )


async def case_action(d, name, parts, services):
    if name in ("o", "t"):
        kind = name
    else:
        kind = parts.pop(0)
    ref = int(parts.pop(0))
    if kind not in ("o", "t") or (kind == "o" and d.support):
        return await d.home()
    async with case_lock(kind, ref):
        case = await db.desk.case(kind, ref)
        item = await (db.get_order(ref) if kind == "o" else db.tickets.get_ticket(ref))
        if not item:
            return await d.show("Запись не найдена.", [[HOME]])
        if name == "o":
            return await order_screen(d, item, case)
        if name == "t":
            return await ticket_screen(d, item, case, int(parts[0]) if parts else 0)
        if name == "file":
            return await attachment(d, kind, item, parts)
        assigned, hold, version = case
        back = ("‹ Вернуться", f"{kind}:{ref}")
        role, working, _ = await db.desk.staff(d.uid, config.ADMIN_IDS)
        if (
            not working
            or role != d.role
            or not d.working
            or int(parts.pop(0)) != version
            or (
                assigned not in (None, d.uid)
                and not (name == "release" and (d.role == "owner" or (kind == "o" and d.full)))
            )
        ):
            if name == "commit":
                await d.event.answer()
            return await d.show(
                "Смена или ответственный изменились. Откройте карточку заново.", [[back], [HOME]]
            )
        if name in ("take", "release"):
            await db.desk.change(d.uid, kind, ref, version, name, override=name == "release" and d.full)
            case = await db.desk.case(kind, ref)
            if kind == "o":
                return await order_screen(d, item, case)
            return await ticket_screen(d, item, case)
        if name == "retry" and kind == "o" and d.full and not hold:
            head = await db.admin_queue.current(activate=True)
            if (
                not head
                or tuple(head[1:3]) != (ref, "details")
                or item.status != "pending"
                or not item.manual_payment_details
            ):
                return await d.show("Повторная отправка недоступна.", [[back]])
            if item.order_type == "p2p_sell":
                try:
                    await orders.deliver_p2p_address(d.bot, item, item.manual_payment_details)
                    success = True
                except TelegramAPIError:
                    success = False
            else:
                success = await services["payment_service"].deliver_saved_details(
                    d.bot, ref, item.manual_payment_details, item.user_id
                )
            if success:
                await db.admin_queue.close_details(ref)
            info = "Реквизиты отправлены повторно." if success else "Доставка не подтверждена."
            await db.desk.log(d.uid, kind, ref, info)
            return await order_screen(d, item, case, info)
        if name in ("review", "commit") and kind == "o" and not hold:
            return await review(d, item, version, parts[0], parts[1] if name == "commit" else None, services)
        if name == "closing":
            return await d.show(
                f"Закрыть обращение №{ref} и уведомить клиента?",
                [[("Да, закрыть", f"close:t:{ref}:{version}:{parts[0]}")], [back]],
            )
        if name == "close" and kind == "t":
            if not await db.tickets.close_ticket(ref, d.uid, expected_last=int(parts[0])):
                return await ticket_screen(
                    d,
                    await db.tickets.get_ticket(ref),
                    case,
                    info="Обращение изменилось. Проверьте последнее сообщение.",
                )
            await db.desk.log(d.uid, "t", ref, "Закрыто")
            info = "Обращение закрыто."
            try:
                await d.bot.send_message(item.user_id, f"Обращение №{ref} закрыто сотрудником поддержки.")
            except TelegramAPIError:
                info += " Уведомление не доставлено."
            return await ticket_screen(d, await db.tickets.get_ticket(ref), case, info=info)
        prompts = {
            "reply": "Введите ответ клиенту.",
            "request": "Какой файл запросить у клиента?",
            "hold": "Опишите причину спора. Обработка оплаты будет приостановлена.",
            "resolve": "Укажите итог спора. Заявка вернётся на проверку без автоматической выплаты.",
            "note": "Напишите внутреннюю заметку. Клиент её не увидит.",
        }
        if name in prompts:
            return await d.show(
                prompts[name] + "\nДо 800 символов. Не указывайте пароли или реквизиты.",
                [[back]],
                prompt=f"{name}:{kind}:{ref}:{version}",
            )
        await d.home()


async def case_input(d, prompt, text):
    name, kind, raw, version = prompt.split(":")
    ref = int(raw)
    back = ("‹ К карточке", f"{kind}:{ref}")
    async with case_lock(kind, ref):
        case = await db.desk.case(kind, ref)
        role, working, _ = await db.desk.staff(d.uid, config.ADMIN_IDS)
        if (
            not working
            or role != d.role
            or case[0] not in (None, d.uid)
            or case[2] != int(version)
            or (kind == "o" and d.support)
            or (name == "resolve" and role not in FULL)
        ):
            return await d.show("Данные изменились. Действие отменено.", [[back]])
        if name in ("reply", "request") and kind == "t":
            ticket = await db.tickets.get_ticket(ref)
            body = ("Прикрепите файл. " if name == "request" else "") + text
            if not ticket or not await db.tickets.add_message(ref, d.uid, True, body):
                return await d.show("Обращение закрыто.", [[back]])
            info = "Ответ отправлен."
            try:
                await d.bot.send_message(
                    ticket.user_id,
                    f"<b>Поддержка · обращение №{ref}</b>\n\n{esc(body, 850)}",
                    reply_markup=keyboard([("Ответить", f"ticket_reply_{ref}")]),
                )
            except TelegramAPIError:
                info = "Ответ сохранён. Уведомление не доставлено."
            await db.desk.log(d.uid, "t", ref, info)
            return await ticket_screen(d, ticket, case, info=info)
        changed = await db.desk.change(d.uid, kind, ref, int(version), name, text)
        if not changed:
            return await d.show("Статус изменился. Действие отменено.", [[back]])
        if kind == "o":
            await order_screen(
                d, await db.get_order(ref), await db.desk.case(kind, ref), "Сохранено в истории."
            )
        else:
            await ticket_screen(
                d, await db.tickets.get_ticket(ref), await db.desk.case(kind, ref), info="Заметка сохранена."
            )
