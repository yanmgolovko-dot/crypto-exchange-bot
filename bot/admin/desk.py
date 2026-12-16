"""Private staff dashboard with one editable message independent of the client panel."""

import html
import secrets
from aiogram import Router, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup

from bot.services.db import db
from bot.config.settings import config
from bot.services.db.desk_repository import ROLES, FULL
from .access import deny
from bot.utils.panel import retire_panel

router = Router()
HOME = ("⌂ Админ-панель", "home")
FIND = ("Поиск", "find")
SCOPES = {
    "all": "Все",
    "mine": "Мои",
    "checks": "На проверке",
    "pending": "Ждём оплаты",
    "tickets": "Поддержка",
    "dispute": "Споры",
    "free": "Свободные",
    "details": "Нужны реквизиты",
    "waiting": "Без ответа",
}
STATUS = {
    "pending": "Ждём оплаты",
    "paid": "Проверка",
    "processing": "В работе",
    "completed": "Завершена",
    "cancelled": "Отменена",
    "expired": "Истёк срок",
    "open": "Открыто",
    "closed": "Закрыто",
}


class DeskInput(StatesGroup):
    text = State()


def esc(value, limit=120):
    raw = str(value or "—")
    return html.escape(raw[:limit], quote=False) + ("…" if len(raw) > limit else "")


def amount(value):
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


class Desk:
    def __init__(self, event, state):
        self.event = event
        self.move_to_bottom = False
        self.uid = event.from_user.id
        self.bot = event.bot
        self.state = state

    async def load(self):
        self.role, self.working, self.since = await db.desk.staff(self.uid, config.ADMIN_IDS)
        self.mid, self.actions, self.origin, self.recent = await db.desk.panel(self.bot.id, self.uid)
        self.full = self.role in FULL
        self.support = self.role == "support"
        return self

    async def show(self, text, rows, *, origin=None, prompt=None):
        await self.state.clear()
        if prompt:
            await self.state.set_data({"desk_prompt": prompt, "desk_role": self.role})
            await self.state.set_state(DeskInput.text)
        if origin:
            self.origin = origin
        buttons = {"role": self.role}
        nonce = secrets.token_hex(6)
        markup = []
        for row in rows:
            group = []
            for title, act in row:
                if act.startswith("="):
                    key = act[1:]
                else:
                    key = f"a2:{nonce}:{len(buttons)}"
                    buttons[key] = act
                group.append(InlineKeyboardButton(text=title, callback_data=key))
            if group:
                markup.append(group)
        opts = dict(
            chat_id=self.uid,
            text=text,
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=markup),
            disable_web_page_preview=True,
        )
        old_mid = self.mid if self.move_to_bottom else None
        if old_mid:
            self.mid = None
        if self.mid:
            try:
                await self.bot.edit_message_text(message_id=self.mid, **opts)
            except TelegramBadRequest as exc:
                if "message is not modified" in str(exc).lower():
                    pass
                elif "message to edit not found" in str(exc).lower() or "can't be edited" in str(exc).lower():
                    self.mid = None
                else:
                    raise
        if not self.mid:
            self.mid = (await self.bot.send_message(**opts)).message_id
        await db.desk.save_panel(self.bot.id, self.uid, self.mid, buttons, self.origin)
        self.move_to_bottom = False
        if old_mid and old_mid != self.mid:
            await retire_panel(self.bot, self.uid, old_mid)

    async def home(self):
        from bot.handlers.exchange import user_managers

        user_managers.pop(self.uid, None)
        counts = await db.desk.rows("""SELECT (SELECT COUNT(*) FROM tickets WHERE status='open'),
           (SELECT COUNT(*) FROM exchange_orders WHERE status='pending'),
           (SELECT COUNT(*) FROM exchange_orders WHERE status IN ('paid','processing')),
           (SELECT COUNT(*) FROM desk_cases WHERE dispute=1 AND kind='o')""")
        tickets, pending, checks, holds = counts[0]
        shift = "На смене" if self.working else "Вне смены"
        text = f"<b>Grand715 · Админ-панель</b>\n{ROLES[self.role]} · {shift}\n\n"
        rows = []
        if not self.support:
            head = await db.admin_queue.current()
            if head:
                _, oid, phase, num, n = head
                title = "Выдать реквизиты" if phase == "details" else "Проверить оплату"
                text += f"<b>Сейчас №{num or oid}</b> · {title}\nДалее в очереди · {n - 1}\n\n"
                rows.append([(f"Открыть №{num or oid}", f"o:{oid}")])
            text += (
                f"Ожидают оплаты · {pending}\nНа проверке и в работе · {checks - holds}\nСпоры · {holds}\n"
            )
            rows.extend(
                [
                    [("Очередь", "queue:all:0"), ("Мои дела", "queue:mine:0")],
                    [("Проверка оплат", "queue:checks:0"), (f"Споры · {holds}", "queue:dispute:0")],
                ]
            )
        text += f"Открытые обращения · {tickets}"
        rows.extend(
            [
                [(f"Поддержка · {tickets}", "queue:tickets:0"), FIND],
                [("Моя смена", "shift"), ("↻ Обновить", "home")],
            ]
        )
        if self.full:
            rows.extend(
                [
                    [("Клиенты", "=admin_users_menu"), ("Архив заявок", "archive:0")],
                    [("Инструменты", "tools"), ("Настройки", "settings")],
                    [("Журнал", "log:all:0:0")],
                ]
            )
        if self.role == "owner":
            rows[-1].append(("Команда и права", "team:0"))
            rows.insert(0, [("💰 Мои деньги", "ops:report:1"), ("Касса", "ops:till:0")])
            rows.append([("Режим и стоп выплат", "ops:control"), ("Сверка", "ops:checks:0")])
        elif self.role == "admin":
            rows.append([("Касса", "ops:till:0")])
        elif self.role == "operator":
            rows.append([("Мои начисления", "ops:shifts:0")])
        if self.full:
            from .monitor import overdue

            waiting = await overdue()
            if waiting:
                text += f"\n⚠ Ожидание от 15 минут · {waiting}"
            rows.append([("Маркетинг", "market:home"), ("Мониторинг", "monitor:status")])
        if not self.support:
            if await db.get_setting("ops_stop", "0") == "1":
                text += "\n⛔ Новые выплаты остановлены."
            if await db.get_setting("ops_mode", "normal") != "normal":
                text += "\nПриём покупок ограничен."
        await self.show(text, rows, origin="queue:tickets:0" if self.support else "queue:all:0")

    async def queue(self, scope, page):
        if self.support and scope not in ("tickets", "mine", "free", "waiting"):
            scope = "tickets"
        if not self.support:
            await db.admin_queue.current()
        items = await db.desk.work(scope, self.uid, page, support=self.support)
        rows = []
        groups = (
            [("tickets", "waiting"), ("mine", "free")]
            if self.support
            else [
                ("all", "mine", "free"),
                ("details", "checks"),
                ("pending", "dispute"),
                ("tickets", "waiting"),
            ]
        )
        for group in groups:
            rows.append([(("• " if s == scope else "") + SCOPES[s], f"queue:{s}:0") for s in group])
        lines = [f"<b>{SCOPES[scope]} · {page + 1}</b>"]
        for kind, ref, num, status, coin, rub, ts, phase, assigned, hold, waiting in items[:6]:
            who = "я" if assigned == self.uid else str(assigned) if assigned else "свободно"
            if kind == "t":
                label = f"Обращение №{ref} · " + ("без ответа" if waiting else "ответили")
            else:
                stage = "Спор" if hold else "Реквизиты" if phase == "details" else STATUS[status]
                label = f"№{num} · {amount(rub)} · {coin} · {stage}"
            lines.append(f"{'💬 ' if kind == 't' else ''}№{num} · {ts[5:16]} UTC · {who}")
            rows.append([(label, f"{kind}:{ref}")])
        if not items:
            lines.append("Здесь пока пусто.")
        origin = f"queue:{scope}:{page}"
        rows.extend([pager(f"queue:{scope}", page, len(items) > 6), [FIND, HOME]])
        await self.show("\n".join(lines), rows, origin=origin)

    async def archive(self, page):
        orders = await db.desk.rows(
            """SELECT id,COALESCE(public_order_number,id),status,amount_rub,crypto_type
            FROM exchange_orders WHERE status IN ('completed','cancelled','expired')
            ORDER BY id DESC LIMIT 7 OFFSET ?""",
            (page * 6,),
        )
        rows = [[(f"№{n} · {amount(r)} · {coin} · {STATUS[s]}", f"o:{i}")] for i, n, s, r, coin in orders[:6]]
        rows.extend([pager("archive", page, len(orders) > 6), [FIND, HOME]])
        await self.show(f"<b>Архив заявок · {page + 1}</b>", rows, origin=f"archive:{page}")

    async def user(self, uid):
        user = await db.get_user(uid)
        if not user:
            return await self.show("Пользователь не найден.", [[FIND, HOME]])
        lines = [
            f"<b>Клиент · {uid}</b>",
            f"{esc(user.first_name)} · @{esc(user.username)}",
            "Заблокирован" if user.is_banned else "Аккаунт активен",
            f"Регистрация · {user.created_at[:10]}",
        ]
        rows = []
        if not self.support:
            stats = await db.get_user_stats(uid)
            lines.append(f"Обменов · {stats['total_orders']} · {amount(stats['total_volume'])}")
            for order in await db.get_user_orders(uid, limit=5):
                rows.append(
                    [
                        (
                            f"№{order.public_order_number or order.id} · {STATUS.get(order.status, order.status)} · {amount(order.amount_rub)}",
                            f"o:{order.id}",
                        )
                    ]
                )
        for t in (await db.tickets.get_user_tickets(uid))[:5]:
            rows.append([(f"Обращение №{t.id} · {STATUS[t.status]}", f"t:{t.id}")])
        if self.full:
            rows.append([("Управление клиентами", "=admin_users_menu")])
        if self.role == "owner" and uid not in config.ADMIN_IDS:
            rows.append([("Права сотрудника", f"staff:{uid}")])
        rows.append([FIND, HOME])
        await self.show("\n".join(lines), rows)

    async def history(self, kind, ref, page):
        events = await db.desk.history(None if kind == "all" else kind, ref, page)
        lines = ["<b>Журнал действий · UTC</b>"]
        for uid, k, r, action, note, ts in events[:5]:
            label = {"o": "Заявка ID", "t": "Обращение", "staff": "Сотрудник", "settings": "Настройки"}.get(
                k, k
            )
            lines.append(
                f"{ts[:16]} · {uid}\n{label} {r} · {esc(action)}" + (f"\n{esc(note, 225)}" if note else "")
            )
        back = ("‹ Карточка", f"{kind}:{ref}") if kind in ("o", "t") else HOME
        await self.show(
            "\n\n".join(lines if events else lines + ["Записей пока нет."]),
            [pager(f"log:{kind}:{ref}", page, len(events) > 5), [back]],
        )

    async def route(self, action, services):
        from .desk_cases import case_action
        from .desk_staff import staff_action

        name, *parts = action.split(":")
        if name == "market":
            from .broadcast import market

            return await market(self, parts)
        if name == "monitor":
            from .monitor import monitor

            return await monitor(self, parts, services)
        if name == "ops":
            from .operations import ops_action

            try:
                return await ops_action(self, parts, services)
            except ValueError as exc:
                return await self.show(esc(str(exc), 220), [[HOME]])
        if name == "home":
            return await self.home()
        if name == "queue":
            return await self.queue(parts[0], int(parts[1]))
        if name == "find":
            return await self.show(
                "<b>Поиск</b>\n\nВведите Telegram ID, @username, реферальный код или номер обращения"
                + ("." if self.support else " или заявки."),
                [[HOME]],
                prompt="find",
            )
        if name == "u":
            return await self.user(int(parts[0]))
        if name == "archive" and self.full:
            return await self.archive(int(parts[0]))
        if name == "log" and (self.full or parts[0] == "t" or (not self.support and parts[0] == "o")):
            return await self.history(parts[0], int(parts[1]), int(parts[2]))
        if name in (
            "purge",
            "purge_confirm",
            "shift",
            "duty",
            "team",
            "staff",
            "role",
            "grant",
            "tools",
            "settings",
            "toggle",
            "apply",
        ):
            return await staff_action(self, name, parts)
        return await case_action(self, name, parts, services)

    async def input(self, prompt, text):
        if prompt.startswith("market:"):
            from .broadcast import preview

            return await preview(self, prompt.split(":")[1], text)
        if prompt.startswith("ops:"):
            from .operations import ops_input

            return await ops_input(self, prompt, text)
        if prompt == "find":
            hits = await db.desk.find(text, self.support)
            rows = []
            for kind, ref, num, status in hits:
                label = {"o": "Заявка", "u": "Клиент", "t": "Обращение"}[kind]
                title = f"{label} №{num} · " + (f"@{status}" if kind == "u" else STATUS.get(status, status))
                rows.append([(title, f"{kind}:{ref}")])
            return await self.show(
                "<b>Результаты поиска</b>" if rows else "Совпадений нет.", rows + [[FIND, HOME]]
            )
        from .desk_cases import case_input

        return await case_input(self, prompt, text)


def pager(base, page, more):
    row = []
    if page:
        row.append(("‹ Назад", f"{base}:{page - 1}"))
    row.append(("↻", f"{base}:{page}"))
    if more:
        row.append(("Далее ›", f"{base}:{page + 1}"))
    return row


async def open_desk(event, state):
    if event.chat.type != "private" or event.chat.id != event.from_user.id:
        return
    desk = await Desk(event, state).load()
    if not desk.role:
        return
    desk.move_to_bottom = True
    await desk.home()
    if (event.text or "").split(" ", 1)[0].split("@")[0] == "/admin":
        try:
            await event.delete()
        except TelegramAPIError:
            pass


@router.callback_query(F.data.in_({"admin_orders_clear_all", "admin_orders_clear_execute"}))
@router.callback_query(
    F.data.in_(
        {
            "admin_toggle_exchange",
            "admin_toggle_payment_mode",
            "admin_toggle_payment_source",
            "admin_toggle_reminders",
            "admin_toggle_user_notify",
        }
    )
)
@router.callback_query(
    F.data.regexp(
        r"^(?:a2:.*|admin_(?:order_manage|order_check|approve|reject|ticket_(?:view|reply|request_file|close))_\d{1,18}|admin_(?:tickets_menu|orders_menu|manage_admins|add_admin|remove_admin|back_main|orders_search|user_search))$"
    )
)
async def open_screen(callback: CallbackQuery, state, **services):
    desk = await Desk(callback, state).load()
    raw = callback.data
    # Opening an order or ticket from a notification should bring the desk into view.
    desk.move_to_bottom = callback.message.message_id != desk.mid
    from .desk_staff import LEGACY

    if raw.startswith("admin_orders_clear_"):
        action = "purge"
    elif raw in LEGACY:
        action = "toggle:" + LEGACY[raw]
    elif raw.startswith("a2:"):
        action = desk.actions.get(raw)
        if not action or desk.actions.get("role") != desk.role or desk.mid != callback.message.message_id:
            return await deny(callback, "Карточка обновлена. Откройте /admin.")
    elif raw in (
        "admin_back_main",
        "admin_tickets_menu",
        "admin_orders_menu",
        "admin_manage_admins",
        "admin_add_admin",
        "admin_remove_admin",
        "admin_orders_search",
        "admin_user_search",
    ):
        action = {
            "admin_back_main": "home",
            "admin_tickets_menu": "queue:tickets:0",
            "admin_orders_menu": "queue:all:0",
            "admin_manage_admins": "team:0",
            "admin_add_admin": "team:0",
            "admin_remove_admin": "team:0",
        }.get(raw, "find")
    else:
        action = ("t:" if raw.startswith("admin_ticket_") else "o:") + raw.rsplit("_", 1)[1]
    if (
        action.startswith(
            (
                "market:send:",
                "ops:commit_",
                "purge_confirm:",
                "commit:",
                "grant:",
                "apply:",
                "close:",
                "duty:",
            )
        )
        and not desk.recent
    ):
        return await deny(callback, "Подтверждение устарело. Откройте /admin.")
    if not action.startswith("commit:"):
        await callback.answer()
    await desk.route(action, services)


@router.message(DeskInput.text, ~F.text.startswith(("/start", "/admin")))
async def typed(message: Message, state):
    data = await state.get_data()
    desk = await Desk(message, state).load()
    if not desk.role or desk.role != data.get("desk_role") or not data.get("desk_prompt"):
        await state.clear()
        return await deny(message)
    text = (message.text or "").strip()
    if text.startswith("/"):
        return await desk.home()
    if not text or len(text) > 800:
        return await message.answer("Введите текст до 800 символов или /cancel.")
    await desk.input(data["desk_prompt"], text)
    try:
        await message.delete()
    except TelegramAPIError:
        pass
