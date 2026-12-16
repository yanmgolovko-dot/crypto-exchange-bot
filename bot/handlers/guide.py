"""Read-only, local order guide. A support ticket requires a separate user message."""

from aiogram import Router, F
from bot.services.db import db
from bot.utils.panel import keyboard
from bot.utils.cards import card
from bot.middlewares.client import reset
from .tickets import TicketStates

router = Router()
BACK = ("‹ Помощник", "fox:menu")
TIPS = {
    "sent": (
        "Уже перевёл деньги",
        "Не плати повторно. Проверь статус заявки. Если оплата прошла, прикрепи оригинал PDF из банка в открытой заявке. Если заявка закрыта или сумма не совпала, сразу напиши в поддержку.",
    ),
    "late": (
        "Монеты не пришли",
        "Открой завершённую заявку и проверь хеш в обозревателе сети. Сверь сеть, адрес и число подтверждений. Если хеша нет или данные отличаются, напиши в поддержку.",
    ),
    "error": (
        "Ошибка в реквизитах",
        "Остановись до перевода. Если ничего не отправлено, вернись к расчёту или отмени неоплаченную заявку. Если перевод уже сделан, не отменяй заявку и сразу свяжись с поддержкой.",
    ),
    "safety": (
        "Как проверить получателя",
        "Сверяй сумму, банк и получателя в текущей заявке. Не используй реквизиты из прошлых обменов или чужих сообщений. Никому не передавай коды, пароли и секретную фразу кошелька.",
    ),
}


def guidance(o, disputed):
    if disputed:
        return "Идёт разбор операции. Не отправляй деньги повторно. Передай уточнения через поддержку."
    if o.status == "pending":
        if not o.manual_payment_details:
            return "Дождись реквизитов в карточке этой заявки. Пока ничего не отправляй."
        if o.order_type == "p2p_sell":
            return "Перед отправкой проверь сеть и адрес в заявке. Если перевод уже сделан, укажи хеш в этой же заявке."
        return "Сверь сумму и получателя в карточке заявки. После оплаты приложи чек в PDF. Если уже оплатил, повторять перевод не нужно."
    if o.status == "paid":
        return (
            "Данные отправлены на проверку. Дождись подтверждения. Не повторяй перевод и не отменяй заявку."
        )
    if o.status == "processing":
        return "Заявка в работе. Следи за статусом в карточке. Повторно платить не нужно."
    if o.status == "completed":
        if o.order_type == "p2p_sell":
            return (
                "Заявка закрыта. Проверь поступление рублей в выписке. Если денег нет, обратись в поддержку."
            )
        if not o.tx_hash:
            return "Заявка закрыта, в карточке нет хеша. Если монеты не пришли, запроси проверку у поддержки."
        return TIPS["late"][1]
    return "Заявка закрыта. Не отправляй деньги по её реквизитам. Если перевод уже сделан, передай номер заявки поддержке."


@router.callback_query(F.data.startswith("fox:"))
async def assistant(callback, state):
    uid = callback.from_user.id
    action = callback.data.split(":")[1]
    await reset(state, uid)
    rows = []
    if action == "menu":
        text = "<b>🦊 Помощник Лис</b>\n\nВыбери заявку или вопрос. Я подскажу следующий шаг по текущему статусу. Сам банк я не проверяю."
        orders = await db.ops.rows(
            """SELECT id,COALESCE(public_order_number,id),crypto_type FROM exchange_orders
            WHERE user_id=? ORDER BY status IN ('pending','paid','processing') DESC,id DESC LIMIT 3""",
            (uid,),
        )
        rows.extend([[(f"№{num} · {coin} · что дальше?", f"fox:order:{oid}")] for oid, num, coin in orders])
        rows.extend([[(item[0], f"fox:{key}")] for key, item in TIPS.items()])
        rows.append([("Все заявки", "user_order_history"), ("Поддержка", "support_entry")])
    elif action in TIPS:
        title, body = TIPS[action]
        text = f"<b>{title}</b>\n\n{body}"
        rows = [[("Мои заявки", "user_order_history")], [("Поддержка", "support_entry"), BACK]]
    elif action in ("order", "ticket"):
        oid = int(callback.data.rsplit(":", 1)[1])
        o = await db.get_order(oid)
        if not o or o.user_id != uid:
            return await callback.answer("Заявка недоступна.", show_alert=True)
        num = o.public_order_number or oid
        if action == "ticket":
            await state.set_data({"subject": f"Заявка №{num}"})
            await state.set_state(TicketStates.waiting_for_first_message)
            text = (
                f"<b>Обращение по заявке №{num}</b>\n\nОпиши проблему одним сообщением. "
                "После отправки его получит поддержка. Не указывай пароли, данные карты и коды."
            )
            rows = [[("Отмена", f"fox:order:{oid}")]]
        else:
            disputed = (await db.desk.case("o", oid))[1]
            from .orders import seconds_left

            left = await seconds_left(o) if o.status == "pending" else None
            hint = (
                "Срок оплаты истёк. Ничего не переводи. Если уже оплатил, напиши в поддержку."
                if left is not None and left <= 0
                else guidance(o, disputed)
            )
            text = f"<b>🦊 Заявка №{num}</b>\n\n" + hint
            rows = [
                [("Открыть заявку", f"user_order_details_{oid}")],
                [("Написать по этой заявке", f"fox:ticket:{oid}")],
                [BACK],
            ]
    else:
        return await callback.answer()
    await callback.answer()
    await card(callback.message, "help", text, reply_markup=keyboard(*rows))
